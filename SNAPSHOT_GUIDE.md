# git seafile-snapshot: User's Guide

How to take, restore and verify whole-tree snapshots of a working directory, ignored files included, with `git seafile-snapshot`. This was chapter 15 of the [User Guide](USER_GUIDE.md); the design, the measurements and the reasoning behind it are in [SNAPSHOT.md](SNAPSHOT.md), the large-file mode is specified in [PAYLOAD.md](PAYLOAD.md), and what changed between releases is in [UPGRADING.md](UPGRADING.md).

## Contents

- [Overview](#overview)
- [1. The vault](#1-the-vault)
- [2. Capturing a snapshot](#2-capturing-a-snapshot)
  - [2.1 What is *not* excluded by default](#21-what-is-not-excluded-by-default)
- [3. Byte-exactness, and why it needs enforcing](#3-byte-exactness-and-why-it-needs-enforcing)
- [4. Restoring and verifying](#4-restoring-and-verifying)
- [5. What the tool refuses to do](#5-what-the-tool-refuses-to-do)
- [6. Several machines, one vault](#6-several-machines-one-vault)
- [7. What it costs](#7-what-it-costs)
- [8. Keeping the vault small](#8-keeping-the-vault-small)
- [9. Large payloads: payload mode](#9-large-payloads-payload-mode)
- [10. Running it on a schedule](#10-running-it-on-a-schedule)

---

## Overview

The remote helper (see the [User Guide](USER_GUIDE.md)) moves *commits*. That leaves one gap the helper cannot close by construction: **a file your `.gitignore` excludes never enters a commit, so no remote helper can ever carry it.** `.env`, a local database, an editor's state directory, build output you would rather not rebuild — none of it reaches Seafile through a push, however many remotes you add.

`git seafile-snapshot` closes that gap. It captures the working tree **as it lies on disk** — ignored files and all — into versioned, byte-exact snapshots stored in a Seafile library, over the same transport the helper already uses. It is its own command (installed with the package; `git-remote-seafile snapshot` is an alias), and it needs no credentials of its own: it reaches Seafile the way `git push` does.

> [!NOTE]
> **Installed with the package.** `pip install git-remote-seafile` provides the helper (`git-remote-seafile`) *and* the snapshot tool as `git-seafile-snapshot` — so `git seafile-snapshot` works anywhere git finds it on `PATH` — and as `git-remote-seafile snapshot`. From a source checkout, `git seafile-snapshot` runs the same program (the file is a thin wrapper around the `git_remote_seafile.snapshot` package, so existing commands and scheduled jobs keep working). (`git seafile-snapshot --help` is intercepted by git, which looks for a man page: ask with `-h`, or run `git-seafile-snapshot --help`.) The diagnostics script `tools/seafile_doctor.py` (README, *Diagnostics for the Seafile desktop client*) still ships with the source and the sdist only.

> [!NOTE]
> **Git 2.25+ if you use exclusions.** The tool stages the surviving paths through
> `--pathspec-from-file`, which arrived in Git 2.25. Without `--exclude` or
> `--default-excludes` it stages with a plain `git add`, where the package's
> documented Git 2.20 floor ([User Guide §5](USER_GUIDE.md#5-installation)) is enough; with them you need 2.25. It does
> **not** fall back to a plain `add` on older Git, and that is deliberate:
> staging first and dropping the excluded paths from the index afterwards would
> read exactly the files the exclude list exists to keep out of the vault.

> [!IMPORTANT]
> **Keep the Golden Rule ([User Guide §2](USER_GUIDE.md#2-the-golden-rule-working-tree-placement)).** The tool does not write to a snapshot's *source* (the one exception is a probe file at the root of a source on a network share, created and removed within a moment to read the share's clock), but **neither the source nor the vault may live in a Seafile-synced folder**: the sync client rewrites files under whatever lives there, and the run refuses it unless you pass `--allow-synced` ([section 5](#5-what-the-tool-refuses-to-do)). The snapshot's *destination* is a Seafile library, and like every other remote of this tool (see the [User Guide](USER_GUIDE.md)) it should be an unsynced one.

## 1. The vault

Pointed at a source directory, the tool maintains a **separate repository — the vault — whose `--work-tree` is that source**:

```bash
git --git-dir=<vault>/.git --work-tree=<source> …
```

The source stays read-only and untouched: nothing is committed into it, no branch is created in it, and its own index and refs are never consulted. The vault does the commiting, and the vault is what you push to Seafile.

Why a separate repository rather than a branch or a subdirectory in the source? Because either alternative would *publish* the ignored files into the source's own history — and, in the subdirectory case, would place snapshot data inside the tree it is trying to snapshot. The reasoning is worked through in `SNAPSHOT.md` §11.

## 2. Capturing a snapshot

Every option has a default, so the first run is the only one that needs an argument — and even that can be just the directory:

```bash
# The whole thing: snapshot C:/code/myproject into C:/code/myproject-vault
# and push it to Seafile, inferring the destination from the source repo
cd C:/code/myproject
git seafile-snapshot

# From elsewhere, naming the tree. The vault defaults to '<source>-vault'.
git seafile-snapshot C:/code/myproject

# What that would do: pushes nothing (it creates the vault if there is none yet)
git seafile-snapshot C:/code/myproject --dry-run

# The same, said explicitly
git seafile-snapshot --source C:/code/myproject \
    --vault C:/code/myproject-vault \
    --remote seafile://code/myproject-vault
```

**The first run teaches the vault what you chose, and later runs remember it.** The destination, branch and exclusions are written into the vault's own config, so a scheduled job can be nothing more than the bare command — and an explicit flag always wins and is written back for next time.

Defaults are resolved most-specific-first:

| Priority | Source | Example |
| :--- | :--- | :--- |
| 1 | The flag you passed | `--remote seafile://backups/app` |
| 2 | What the vault remembered | the remote from the last run |
| 3 | The source repository | `seafile://code/app` → `seafile://code/app-vault` |
| 4 | The current directory | source = `.` (inside a git repository: the repository root), vault = `<source>-vault` |

`--no-push` overrides the remembered or derived remote *for that run* — it pushes nothing (neither the vault nor the code repo) and leaves the vault's memory alone, so a one-off local run does not unhook a scheduled job. `--dry-run` previews the run — the vault is initialised if missing and the snapshot is built into its index, so the diff is real — without moving the branch, pushing, or touching the remembered settings.

| Flag | Effect |
| :--- | :--- |
| `SOURCE` (positional) or `--source <dir>` | The tree to snapshot. Default: the current directory, or the repository root when that is inside a git repository. A subfolder of a repository is refused: a snapshot is of the whole repository. |
| `--vault <dir>` | Where the vault repository lives. Default: `<source>-vault` beside the source. |
| `--remote <url>` | The Seafile destination. Default: remembered, else derived from the source's own `seafile://` remote. `restore`, `drill`, `payload verify` and `payload gc` without it take the one the vault remembers, and its branch, when they run in the source folder or in the vault itself (or, for the two payload commands, with `--vault`); each says which it took. |
| `--branch <branch>` | The vault branch holding the snapshots. Default: `snapshot` — one shared chain across machines ([section 6](#6-several-machines-one-vault)). `--branch snapshot-<host>` gives per-machine chains instead. |
| `--exclude <glob>` | Repeatable. Skip matching paths, e.g. `--exclude node_modules`. The vault remembers them; typing any takes the place of all remembered ones, so type every one each time you change them (the run warns about those that no longer count). `./x`, `/x` and an absolute path inside the source name that folder: `/x` is the top folder only in a new vault (as git reads it); a vault that remembered `/x` before 0.12 keeps "any folder of that name" until you run the command the tool prints. |
| `--default-excludes` / `--no-default-excludes` | Add the recommended junk exclusions ([section 2.1](#21-what-is-not-excluded-by-default)) and every Python virtualenv found (a directory holding `pyvenv.cfg`, whatever it is called), or explicitly not. `build`, `dist` and `venv` are source in some projects, so each directory of that name is left out only where git ignores everything in it (outside a repository: where a project file such as `package.json` sits beside it); any other is captured and named in a `Note:`. A recommended name is also kept for a run when the source's own git repository tracks a file it matches. The vault remembers the choice and works the expansion out again each run, and every run lists what it left out, directory by directory. An explicit `--exclude` is always honoured. |
| `--refuse-secrets` | Stop the run, before the branch moves and before anything is pushed, when a captured path looks like a credential (`.env`, keys); `--exclude` it to go on. Without the flag the paths are only listed. |
| `--record-mtimes` / `--no-record-mtimes` | Record (or not) the modification time of git-stored files in `.seafile-payload/mtimes.json`. On by default for a run that pushes to a `seafile://` remote; an explicit choice is remembered by the vault. |
| `--message <text>` | Override the snapshot commit message. |
| `--code-remote <name>` | Also `git push <name>` in the source repo first; the name is validated up front. |
| `--no-push` | This run pushes nothing and changes no remembered setting. |
| `--dry-run` | Report what would be committed and pushed, and do neither. |
| `--allow-synced` | Proceed even when the source, the vault or a restore destination is inside a Seafile-synced folder ([section 5](#5-what-the-tool-refuses-to-do)). The sync client rewrites files under Git, so this is for a library you have made inert (auto-sync off, or `seafile-ignore.txt` covering it). |
| `--payload-min-size [<size>\|auto]` | **Payload mode.** Selected files are not put through git: each is SHA-256-hashed and uploaded **by hash** to `<path>/payload2/` inside the vault's remote directory (a name carries the hash; an index file the repository log names lists the names that exist), and the commit records a manifest. With no value, or `auto`: files of 64 MiB or more, plus files of 4 MiB or more that do not compress. With a size (`64M`, `1G`): files of at least that size. A restore downloads and verifies them. Objects are never overwritten or deleted by a run, so a snapshot costs nothing to keep and a rename uploads nothing. Needs a remote; cannot be combined with `--no-push`; `0` turns it off. The setting is remembered by the vault after a complete run, so later runs need no flag. Put SOURCE first, or write `--payload-min-size=auto`. See PAYLOAD.md. |
| `--payload-auto-ratio <R>\|measure` | With the `auto` payload rule, a file of 4–64 MiB goes to payload when a sample of it keeps at least *R* of its size under a fast deflate (default `0.9`: only data that barely compresses). A lower value (e.g. `0.5`) sends moderately compressible data to payload instead of deflating it through git, which is faster when deflate is slow next to your link and gives up git's delta compression between snapshots. `0 < R <= 1`; remembered by a complete real run. A **new vault** with a gigabyte or more of such data measures your deflate speed and your link once on its first real run (four 16 MiB probe files, uploaded and deleted) and remembers a cut-off between `0.5` and `0.9`; an existing vault, or one whose remote already holds payload objects, keeps `0.9` until you set it, and `measure` measures again. A vault that moves files in or out of git by changing it does so once, on the next run. Every run (and `--dry-run`) with the `auto` rule prints a `placement:` line (how many files and bytes go to payload and stay in git) and, when a lower cut-off would plainly be faster on your machine and link, a `Hint:` line saying how many files it would move and the time it would save; the tip changes nothing. |
| `--payload-skip-changing` | With payload mode, a payload file that changes while it is being read or uploaded (a database, a mailbox, a VM disk) is **left out of this snapshot**, named in a `Warning:`, instead of failing the run and snapshotting nothing. Its last stored version stays in the newest earlier snapshot that has it, **until `--payload-keep` ages that snapshot out**: a file that is skipped run after run is in none of the newer snapshots, so with a short `--payload-keep` its only stored version can be deleted by `payload gc --payload-delete`. `payload gc --payload-keep N` names such paths (a count and the first five) before it deletes anything. The next quiet run captures the file again. Not remembered; the default is an error. |
| `--payload-rehash` | With payload mode, ignore the hash cache for this run and hash every payload file again (a tree whose timestamps were restored by a copy tool, or a periodic audit). A real run **remembers** `--payload-min-size` in the vault, so a later bare run keeps using it (`0` is remembered too). |
| `payload gc` | **Payload retention.** Report the stored objects no snapshot references (in any ref of `--remote`, or the local `--vault`, which must be a vault, whose branches and tags count: a commit made there by hand on a detached `HEAD` does not). With `--payload-delete` it takes them out of use in one entry of the repository log; `git-remote-seafile gc <url>` deletes the files a month later. A restore can still use a taken-out copy during that month. Refuses to act when it finds no manifest, an unreadable one, or a Seafile conflict copy of a ref. |
| `payload verify [<n>\|all]` | **Payload audit.** Download *n* randomly chosen objects (default 20, or `all`) of the newest snapshot of `--remote` and check each against its SHA-256; exit non-zero and name the damaged ones, and those whose only whole copy is one a cleanup took out of use (with what to move in the web interface; `gc` keeps such a copy until then). The server cannot report a content hash, so this is the only way to find an object damaged after it was stored. About 85 MiB/s: all of a 111 GB payload takes roughly 25 minutes. |
| `status` | **Is my backup current?** Reports, without staging, hashing or uploading anything: the last snapshot's time and size, what changed in the source since it (a size-and-mtime comparison against the records that snapshot wrote — the manifest for payload files, `mtimes.json` for the git-stored ones), the settings the next run would use, and whether the vault is locked. The comparison is a heuristic and the report says which way it errs: a change that keeps the stats its record holds hides (size and mtime for a payload file and for a git-stored one whose snapshot recorded sizes; mtime alone for an older snapshot's git-stored files), and a file whose time changed without its content shows as changed though the next run would find nothing new. The library's quota is not reported, and it never contacts the remote: its `pushed` line is what this vault recorded at its last push (`yes`, `NO -- N snapshot(s) were taken after the last push`, or `not recorded` for a vault that has not pushed since it began keeping the record), not a look at the server. It does not combine with `--no-push` or `--dry-run`. `--json` carries the counts in `result.status`. |
| `drill [<n>\|all]` | **Restore drill.** Prove the newest snapshot of `--remote` restores: clone it into a temporary directory, check every file byte-for-byte, run `git fsck`, download *n* randomly chosen payload files (default 10) and check their SHA-256, then delete the directory. It needs the disk for the whole vault; set `TMP` / `TMPDIR` to use a bigger volume. A failed drill keeps the directory and names it; the next drill, 12 hours later or more, takes it away. `--ref snapshot~3` drills an older snapshot. |
| `--json` | One JSON document on stdout (`schema`, `mode`, `status` of `ok`/`warnings`/`failed`, `exit_code`, `seconds`, `warnings`, `error`, `result`); the human text moves to stderr. A usage error exits 2 and still writes one document (status `failed`, the reason in `error`). |
| `--exit-warnings` | Exit `3` instead of `0` when the run completed but printed a `Warning:`. Off by default, so a job that works today does not start failing. |
| `--payload-keep <n>` | With `payload gc`, count only the newest *n* snapshots of each branch and tag as using objects, so older snapshots expire: their exclusive objects are taken out of use by `--payload-delete` (and deleted by `gc` a month later) and those snapshots can no longer be restored. Default: keep all. |
| `--payload-delete` | With `payload gc`, act (take unused objects out of use through the log); default: report only. A push that lands while the run decides stops it with "run again"; nothing is lost. |
| `restore` | Restore a snapshot instead of taking one; requires `--remote` and `--into` ([section 4](#4-restoring-and-verifying)). |
| `--into <dir>` | Destination directory for `restore`. |
| `--ref <rev>` | Which snapshot to restore: a branch, a tag, a commit or a revision such as `snapshot~3`. Default: the vault branch tip. Only meaningful with `restore` and `drill` — passing it without one is an error, not a no-op. |
| `--only <path>` | With `restore`, restore only this file or folder (repeatable). The path is relative to the snapshot's root, written with `/`, and matched literally and by whole components: `raw` does not select `deep/x/raw`, and there are no wildcards. A value that matches nothing is refused before anything is written, with the snapshot's own spelling suggested for a near miss. Only the files named are written and only their payload objects downloaded; the git history still arrives whole. The proof covers the selection. **Do not commit in the restored folder:** the paths left out would be missing from the commit. If the volume cannot hold a name, even outside the selection, restore warns and exits 3: restore on a volume that supports those names. |
| `--verify` | With `restore`, also run `git fsck` over the clone. |

**Scheduled runs: exit codes and `--json`.** `0` is done (a warning may have been printed), `1` failed (`Error:` on stderr), `2` the command line was wrong, and `3` — by default for a `restore` or `drill` that left a file or name out, or a `payload gc` that finds objects the newest snapshot needs missing; with `--exit-warnings` also for any run that printed a `Warning:`. With `--json` stdout is exactly one JSON line (`status` is `ok`, `warnings` or `failed`), so a job can alert with `jq -e '.status == "ok"'` and attach `.warnings` or `.error` to the notification. A payload object is proven present by its listed size only, so a same-size damaged object is reused until `payload verify` or a restore finds it: add `payload verify 20` to the scheduled recipe (a random sample each night finds damage within days) and `payload verify all` now and then. Run `status` nightly (it reads local state only) and `drill` now and then (monthly, not nightly: it downloads the vault once) so the first restore is not the day you need it. The full automation contract — including the three-valued `result.status.pushed` and what an AI agent may run without asking — is assembled in [AUTOMATION.md](AUTOMATION.md). Details: SNAPSHOT.md, *Exit codes and `--json`* and *Restore drill*.

**An unchanged tree commits nothing.** The tool compares the new tree against the previous snapshot and stops if they match, so a scheduled job — hourly, say — costs a directory walk and a push that transfers nothing. This is what makes it safe to run far more often than you would run a backup.

### 2.1 What is *not* excluded by default

**The project's own `.git` is never in a snapshot**: its commits, branches, tags and stashes are not backed up by this tool. Push the repository too: `git push`, or `--code-remote origin`, which makes every snapshot run do that push first (it pushes what a plain `git push origin` would, so a branch or a stash that is only on this machine needs a push of its own). A restored folder does have a `.git`, but it is a clone of the vault, whose history is the snapshots. A repository nested in the tree is treated the same way: its files are captured, its `.git` is not.

Of the files, nothing is left out unless you say so. **On your first run at a terminal** (no vault yet, no `--exclude`, `--default-excludes` or `--no-default-excludes` given, not `--json` or `--exit-warnings`) the tool lists the reproducible directories it found, each with its size, and asks `Leave them out of this and later snapshots? [Y/n]`. A yes is the same as `--default-excludes` (committed source is kept, virtualenvs are found by `pyvenv.cfg`, `build`, `dist` and `venv` are offered only where git ignores everything in them, the vault remembers it); a no captures everything. It never asks again, and an unattended run never asks. Without that answer the tool captures the whole tree, including `node_modules/`, `dist/` and `__pycache__/`, and then **tells you** what it noticed:

```
Warning: the snapshot includes reproducible build output that is usually not worth
backing up.  Leave it out next time with --default-excludes, or explicitly:
  --exclude 'build' --exclude 'dist' --exclude 'node_modules' --exclude '*.pyc'
```

It is a `Warning:` the first time the vault sees these folders. Every later run that finds the same ones says it as a `Note:`, so a standing job with `--exit-warnings` is not a failed job for ever; a folder that is new to the vault warns again.

This is deliberate. A snapshot is a backup, and the one failure that cannot be forgiven is a backup that quietly omitted the file that mattered. `node_modules` is reproducible; `.env` is not; the tool cannot tell them apart, so it does not try. `--default-excludes` adds exactly the set above, on top of anything you passed to `--exclude`, with two safeguards because some of those names are source in some projects (`src/build/make.py`, a `dist` of hand-signed releases, a package called `venv`):

- **`build`, `dist` and `venv` are decided one directory at a time.** A directory of that name is left out only where git has nothing to commit under it (everything inside is ignored), or, in a tree that is not a git repository, where a project file (`package.json`, `pyproject.toml`, `Makefile`, `Cargo.toml` and the like) sits beside it. Any other is **captured**, and the run says so: `Note: --default-excludes keeps 'src/build' for this run ... Pass --exclude 'src/build' to leave it out anyway.` An explicit `--exclude` is always honoured. `node_modules`, `__pycache__`, `*.pyc` and virtualenvs (found by `pyvenv.cfg`) stay excluded by name, except where the source's own repository, or a repository embedded directly in it, tracks a file inside. A `build`, `dist` or `venv` inside an embedded repository (a nested git repository that is not a submodule) is captured too, because the outer repository cannot say what the nested one tracks.
- **Nothing is left out unseen.** The vault remembers that you chose `--default-excludes`, not what it expanded to, so the directories are worked out again on every run (a `build/` that later gains source stops being left out), and every run that leaves something out lists it, one line per directory or glob with its file count:

```
excluded: 4112 path(s) left out:
  *.pyc  (40 file(s))
  node_modules  (4071 file(s))
  pkg/dist  (1 file(s))
```

On macOS, a default directory below a folder with accented or other non-ASCII letters may not be recognised, and is then captured: more is stored, nothing is left out.

A vault made by an earlier version remembered the expanded patterns (`build`, `dist`...) as ordinary excludes and keeps applying them; run once with `--no-default-excludes`, then with `--default-excludes`, to switch it to the per-directory rule.

## 3. Byte-exactness, and why it needs enforcing

A snapshot tool that quietly changes your files is worse than none. Git will rewrite line endings on checkout if `core.autocrlf` says so, and on Windows the trap is sharp: **Git for Windows sets `core.autocrlf=true` in its *system* config**, so `git config --global core.autocrlf` reports nothing while the effective value is `true`, and a fresh `git init` inherits it.

The vault therefore pins, for itself:

```
core.autocrlf=false
core.safecrlf=false
core.longpaths=true
core.quotepath=false
core.fsmonitor=false
core.untrackedCache=false
```

and writes this into its own `info/attributes`:

```
* -text -filter -ident -working-tree-encoding
```

`info/attributes` **outranks** any `.gitattributes` copied from the source, which is what makes the pin hold. Three details worth knowing, because all were learned the hard way:

- **An attributes override must name *every* attribute class it means to neutralise.** `* -text` alone does **not** disable `filter`: a source `.gitattributes` carrying `filter=lfs` still applies, and the vault silently stored a **130-byte LFS pointer** while the real bytes went nowhere.
- **Paths over 260 characters and non-ASCII names are pinned.** `core.longpaths=true` allows deep directory structures on Windows, while `core.quotepath=false` ensures multi-byte international filenames (such as Thai, CJK, or accented Latin) remain legible in snapshot diffs and status output instead of being C-quoted as octal escapes (e.g. `\340\270...`). (If your source repository's own `git status` shows octal escapes, set `git config core.quotepath false` or `git config --global core.quotepath false`).
- **A plain `git clone` of the vault is lossy.** `info/attributes` is not carried by a clone; the source's `.gitattributes` is. Restoring by cloning the vault by hand can therefore hand you the wrong bytes. That is why `restore` exists.

## 4. Restoring and verifying

```bash
# Rebuild a tree into a target directory, verifying byte-exactness
git seafile-snapshot restore \
    --remote seafile://backups/myproject \
    --into ~/restored

# Any revision works -- e.g. roll back three snapshots
git seafile-snapshot restore \
    --remote seafile://backups/myproject --into ~/restored --ref snapshot~3

# Additionally run `git fsck` over the vault
git seafile-snapshot restore \
    --remote seafile://backups/myproject --into ~/restored --verify
```

`restore` takes `--remote` (the vault to restore from; in the source folder the one
its vault remembers is the default) and `--into` (a new, empty directory); `--source` and `--vault` do not apply — the tree comes from
the remote, and the guard refuses flags that would be ignored. `restore`
clones `--no-checkout`, re-applies the settings above, then checks out — a run that stops before
it wrote a file (nothing at that address, a mistyped `--ref` or `--only`) leaves no folder behind — and
verifies the result on **every** run with

```bash
git hash-object --no-filters -- <path>
```

which hashes the bytes as they lie on disk. That is the only one of Git's three hash checks that cannot be fooled:

| Check | What it hashes | Fooled by a mangled checkout? |
| :--- | :--- | :--- |
| `git status --porcelain` | the file *through* the filters | Yes — compares filtered bytes to filtered bytes |
| `git hash-object` | the file after the clean filter | Yes — the filter can normalise the difference away |
| `git hash-object --no-filters` | the raw bytes on disk | **No** — and it holds for *any* checkout, including one you made by hand |

> [!NOTE]
> **A symlink restored onto Windows without `core.symlinks` is written as a text file, and the restore says so.** Git checks a `120000` entry out as a plain text file whose contents are the target path. That is a platform that cannot represent the entry, the same class as a name Windows cannot hold: the restore prints a `Warning:` listing each such link (exit 3 under `--exit-warnings`), restores and verifies everything else, and ends with `(N link(s) written as text)`. It does this only when git itself reports `core.symlinks=false` and the file holds exactly the link's target; any other difference is still a mismatch and stops the run. The blobs are intact: enabling `core.symlinks` (Developer Mode, or an elevated process) and restoring again reproduces the links. Symlinks are verified by reading the link itself, never by `hash-object`, which on POSIX would follow the link and hash its target.

**To go on working on a new machine**, `git clone` the project itself, then copy in from the restored folder the files git ignores or that were never committed. The restored folder's own `.git` is the vault's (its history is the snapshots), so `git push` and `git log` there are not the project's.

## 5. What the tool refuses to do

- **It will not stage a tree the vault's volume cannot hold.** Before the first byte is staged the tool estimates the new object storage (tree size scaled by the sampled compressibility, minus what the vault already holds) and refuses when that exceeds the free space less 1 GiB; `--allow-low-disk` overrides. A 130 GiB tree on a volume with 60 GiB free is refused with the numbers rather than filling the disk; narrow the tree with `--exclude` or point `--vault` at a bigger volume.
- **It will not push the vault to one of the source's own code remotes.** A whole-tree backup legitimately contains `.env`, keys and build artefacts; pouring that into a shared code library is almost never what anyone wants. If the vault's destination collides with a URL in the source's `remote.*.url` / `remote.*.pushurl`, the push is refused and the colliding remote named.
- **It reports credential-shaped paths when that set is new.** The first run says so, and a later run says so again only when the set of paths changes (a new key file, a `.env` that was not there); the vault remembers a digest of what it last warned about. Said on every run it would be noise, and it would make `--exit-warnings` exit 3 for ever on any tree with a `.env`. A dry run never uses the warning up. This is a *warning, not a refusal* — a full backup *should* capture `.env`; the point is to find out before the first push, not after.
- **It will not run on a stale lock.** A `seafile-snapshot.lock` left behind by a killed process is detected by checking whether the owning PID is still alive -- and, since 0.9.2, whether it is still the *same process* (the lock records the process's start time, because Windows recycles pids and a crashed nightly run's number soon belongs to something long-lived) -- and reclaimed rather than blocking every future run (by an atomic rename and a second read of the file, so two runs started together cannot both take it). When the whole process group dies mid-staging (a power cut, `kill -9` on the group), git's own `.git/index.lock` in the vault can stay behind too; the next run then stops with `Unable to create '.../index.lock': File exists` and says what to do: delete that file (after checking that no git process is running on the vault) and run again. The vault is not damaged (measured: `git fsck` clean, and the tree after the rerun equal to a clean run's).
- **It will not leave a hole for a directory it cannot read.** `git add` only prints a warning for a directory it cannot open and carries on, so everything under it would be missing from the snapshot with exit 0. The run stops and names it; make it readable, or `--exclude` it on purpose.
- **A vault belongs to one source tree.** The vault records the source directory it first saw and refuses a run that points a *different* tree at it — mixing two trees into one linear chain of snapshots is not something a later reader could undo. Give each tree its own vault.
- **Neither the source nor the vault may live in a Seafile-synced folder.** Checked at startup, before anything is written. The sync client rewrites files underneath whatever lives in a synced folder and competes with Git for every path — the exact problem this tool exists to avoid.
- **A snapshot run will not take a repository of your own for its vault.** The default name is `<source>-vault`. If a git repository of that name is there and no snapshot run made it, the run stops before it writes anything: name another folder with `--vault`. A clone of a vault is a vault.
- **`--code-remote <name>` must name a real remote** of the source. Without this check a typo would fail *after* the snapshot was built, leaving a commit for a run the user reads as failed.
- **It will not take another repository for a vault.** With no `--branch` and no `--ref`, `restore` and `drill` take the branch `snapshot`, or a vault's only branch when it has another name. A repository with no branch `snapshot` and no commit made by a snapshot run (your code repository, say) is refused: restoring it would prove nothing about your backup. `--ref main` restores a branch of it when that is what you want.
- **Flags that would otherwise be ignored are errors.** `--ref` without `restore` is the sharp one: a run meant to restore an *old* snapshot would quietly take a *new* one instead. `--no-push` together with `--remote` is contradictory and also refused.

## 6. Several machines, one vault

A vault is a Git repository, so it can be pushed to from more than one machine — but each machine needs to branch from the **remote tip**, not from its own local branch. Getting this wrong is subtle: the second machine's push is rejected `(fetch first)` **and its local branch still moves**, so the first run looks like it worked while every later run fails. The tool fetches the remote tip and bases on it, retries once by re-parenting if it loses a race, and rolls its local branch back to what the remote holds if a push fails. If this machine took snapshots while offline and another pushed meanwhile, the next run keeps this machine's on a branch of their own in the vault (`snapshot-kept-<id>`; `git -C <vault> branch` lists them) and continues from the remote's.

By default all machines append to **one** shared chain on `refs/heads/snapshot`; the hostname in each snapshot's commit message is how `git log` says which machine saw which tree (`SNAPSHOT.md` §6 documents the reading). If you would rather keep per-machine chains, pass an explicit `--branch snapshot-<hostname>` — supported, but never the default, and the divergence handling above is what makes the shared chain safe.

## 7. What it costs

Measured on real pushes, not estimated (`SNAPSHOT.md` §8):

| Situation | Transferred |
| :--- | :--- |
| A 486 KB tree with one 4 KB and one 10 KB file changed | 31 KB |
| Nothing changed | **0 KB — and no commit** |
| A 1-byte edit to an 8 MB file | +8202 KB, until `git-remote-seafile gc` merges it (it does once there are 20 small packs) |
| A 32 MB file snapshotted three times | remote grows 33 → 65 → 97 MB |

The last row is the one to watch: a large file that changes daily adds its own size to the Seafile library every day. Run `git-remote-seafile gc <url>` ([User Guide §10](USER_GUIDE.md#10-cleaning-up-git-remote-seafile-gc)) on the *vault's* remote periodically — or keep large build artefacts out with `--default-excludes` ([section 2.1](#21-what-is-not-excluded-by-default)).

## 8. Keeping the vault small

Every snapshot commit writes new objects into the vault's local object store, and like any repository they accumulate in tiers: loose objects (one file per object — what a fresh clone or first commits produce), incremental packs, and full packs after consolidation. The tool maintains the first two tiers itself; the remote tier is the helper's job ([User Guide §10](USER_GUIDE.md#10-cleaning-up-git-remote-seafile-gc)).

- **Automatic incremental repack.** Before each push that has a destination, the tool measures its own loose tier, and once it passes 256 MiB it runs `git repack -d` + prune — consolidating *loose objects only*, never touching existing packs. (An object-*count* trigger already exists in git itself: the `git fetch` this tool runs launches `gc --auto` once about 6,700 loose objects exist.) It is best-effort: a failure is reported and the push proceeds anyway.
- **Manual full reset.** `--full-repack` runs `git repack -ad` + prune over the whole store, collapsing everything into one pack. Use it after large deletions or when the local pack count has grown high; nothing runs it automatically.
- **Report.** `maintain --vault <vault>` needs no source and runs from any directory. It changes nothing: loose/object/pack counts, object-store size against free disk space, and the storage profile (below).

**Large raw payloads get a storage profile, decided once from a sample.** Two git costs scale with raw bytes and buy nothing on data that neither compresses nor deltifies: staging deflates every blob (42 MB/s on incompressible data, 131 MB/s with `core.compression=0`), and `pack-objects` — the helper's push and the vault's own background `gc --auto` — runs a delta search over every blob below `core.bigFileThreshold` (default 512 MiB), which measured 8–10 MB/s regardless of the compression level. On a 20 GB+ tree that is the difference between minutes and a timeout.

Before the first staging the tool samples the tree (a few chunks from each of up to 32 of the largest files — about 24 MiB of reads however large the tree is). When the tree is at least 2 GiB, big files (≥ 1 MiB) hold at least half of it, and the sample keeps ≥ 50 % of its size under a fast deflate (compressing on one core costs more time than the bytes it saves cost on the wire, so only data that shrinks to under half is left on the slow path), the vault is switched to the **raw profile**: `core.compression=0` and `core.bigFileThreshold=50m` in the vault's own config, with one line saying so and how to undo it. Nothing about the *content* changes — only storage encoding and packing strategy, which are safe to flip at any time.

- The decision is remembered (`snapshot.profile`) and not repeated. A vault that began small and grew past 2 GiB is sampled again once per doubling of the tree, before the run stages (so the run that grew the tree already uses the verdict).
- A vault where you have set `core.compression` yourself is never second-guessed.
- `--no-object-compression` applies the raw profile unconditionally. It is the vault's setting for every later run, so a `--no-push` run refuses it (that run remembers nothing); a `--no-push` run that would pick a profile uses it for that run only.
- `--dry-run` takes the sample and reports what a real run would do, without writing it.

**Long steps show a heartbeat and are killed only when nothing is happening.** (At a terminal, whatever else waits for the server or for git for more than 5 seconds says `Note: still working: ...`.) Staging, repacking, cloning, joining a vault's history (the fetch) and capturing an embedded repository print "still staging the tree ... 4m12s (9.0 GiB written to objects; up to about 28.6 GiB expected, at most 9m30s left)" once a minute (the expectation is an upper bound from the free-space estimate, and is left out when there is none or the step has passed it). A step is killed only if its object directory stops growing for 30 minutes (`SEAFILE_SNAPSHOT_STALL_LIMIT` raises that, in seconds) — a *sliding* limit, so a slow-but-real run survives and a dead disk does not. The push step is never killed for silence (its upload is silent by construction, and a dead link fails on the helper's own HTTP timeout), and children inherit `SEAFILE_GIT_TIMEOUT` = the same horizon unless you set one. A git call that carries no progress to measure (`ls-files`, `update-index`, `write-tree`) is bounded by the clock instead, ten minutes by default (about 1.3 million files at the measured 0.5 ms a file on NVMe; more on a slow disk); `SEAFILE_SNAPSHOT_GIT_TIMEOUT` raises it, in seconds, and the error that kills a child names it. Both variables take a finite number of seconds above zero; `inf`, `nan`, `0` or a negative number is warned about and ignored (the default applies), and a value above 10,000,000 seconds is capped at it. While payload objects upload, a `progress:` line once a minute says how much is done, the average rate and about how long is left (`progress: 41.2 GiB of 292.0 GiB uploaded (14%), 52 MiB/s, about 1h20m left`).

**Staging writes the objects in parallel first, as far as the disk allows.** On a first run, or after many changes, a `staging: writing 222387 file(s) (3.2 GiB) with up to 16 parallel git processes, found by measuring` line says that `git hash-object` processes are writing the new objects before the ordinary `git add` records them. How many is found on your disk: one process first, then 2, 4, 8 and so on while each step is at least 15% faster. On NVMe that reached 8 (449 to 2,201 files/s); on a disk where two are no faster than one, the step stops after a few hundred files and says `staging: parallel writing did not help on this disk`, and `git add` does the rest as it always did. Measured on 20,000 files (254 MiB, NVMe): 41.6 s for `add` alone, 17 s with the parallel step in front of it, and the recorded tree is identical. The step is an optimisation and nothing depends on it: a file that changes under it is left to the `add`, which reports any error. Trees under 2,000 changed files, and runs where nothing changed, skip it. `SEAFILE_SNAPSHOT_STAGE_WORKERS=N` forces exactly N processes with no measuring; `1` turns the step off.

**An incremental run hands `git add` only what changed.** A run that leaves files out (`--exclude`, `--default-excludes`, and always on Windows) passes `git add` a list of paths, and git compares each listed path with every file it already has, so a list of every file of a 222,000-file tree took 22 minutes where a list of the 2,600 new ones takes seconds. The run lists only the new and modified files and says so: `staging: 2612 of 224102 path(s) are new or changed; the rest are already in the vault index`. A file that was only touched (new time, same bytes) is brought up to date in the index and not read again. A file that changes while git reads it (`short read while indexing`) is tried again twice, two seconds apart, before the run stops; if it is always being written, `--exclude` it. A list of 10,000 or more files (a first run, a large change) goes to `git update-index` instead, which does not do that comparison and records the same tree: 43 s against 121 s for 80,000 files on scratch data.

**The vault's remote is a remote.** Every push adds one small packfile there, so the [User Guide §10](USER_GUIDE.md#10-cleaning-up-git-remote-seafile-gc) suggestion to run `gc` applies to it exactly as to any other — and SNAPSHOT.md §8's large-files caveat is the reason to watch it.

The full design — the alternatives that do not work, the nested-repository analysis (the measured capture shipped in 0.9.1), the own-review findings, and a comparison with restic and Borg — is in [SNAPSHOT.md](SNAPSHOT.md).

## 9. Large payloads: payload mode

A vault carries every file *through git*: each is hashed, written as a loose object,
packed, uploaded. For a tree that is mostly large, immutable, already-compressed
data -- rasters, archives, arrays, video -- that is pure overhead: a second local
copy, a long staging pass, and a pack cap. **Payload mode** keeps such files out of
git. Each is hashed (SHA-256) and stored on the server under that hash, inside the
vault's own remote directory (`<path>/payload2/`, in a vault made or upgraded by 0.12; `<path>/payload/objects/` in an older one); the snapshot records a
manifest (path, mode, size, hash, mtime) instead. Measured on a real server: a 131 GiB
tree (633 payload files, 124.6 GB) snapshotted in 38 minutes and restored
byte-exact.

```bash
# Take a snapshot. Payload mode is on by default ('auto'): files of 64 MiB or more,
# plus files of 4 MiB or more that do not compress, go to the server by hash. A size
# works too (--payload-min-size=100M); put the source first, or use the = form.
git seafile-snapshot C:/code/flood --default-excludes

# The vault remembers the setting; a bare run keeps using it.
git seafile-snapshot C:/code/flood

# Turn it off (remembered): every file goes through git, as in 0.8.8.
git seafile-snapshot C:/code/flood --no-payload

# Restore is the same command as always; it downloads and verifies the payload.
git seafile-snapshot restore --remote seafile://code/flood-vault --into D:/restored --verify
```

What to know:

- **Each run says where its files went, and the cut-off is tunable.** With the `auto`
  rule, files of 4 MiB or more are decided by a sample of how well they deflate, and the
  run prints a `placement:` line (files and bytes to payload and in git) and, when a
  lower cut-off would plainly be faster on your machine and link, a `Hint:` line. The
  default cut-off is `0.9` (only data that barely compresses leaves git);
  `--payload-auto-ratio R` changes it, and is remembered. A **new** vault with a
  gigabyte or more of compressible 4--64 MiB files measures your deflate speed and
  link once on its first real run (four 16 MiB probe files, uploaded and deleted;
  a crash can leave one, named `probe-*` directly under `payload2/`, which the next
  probe or `--payload-delete` run removes once it is a day old) and remembers a cut-off between `0.5` and `0.9`. An existing vault is
  never re-tuned on its own; `--payload-auto-ratio measure` measures again.
- **It is on by default, and remembered.** With a `seafile://` remote and a push, a
  run uses `auto` unless the vault remembered something else. A tree with no file
  that big is snapshotted exactly as before: no manifest, no server directory. A run
  that cannot use it (no remote, a remote that is not `seafile://`, `--no-push`)
  simply does not. A complete real run stores the setting in the vault
  (`--no-payload`, or `--payload-min-size 0`, turns it off and is remembered too); a
  preview never writes it. A vault whose last snapshot used payload mode refuses a
  run that would put its large files back into git by accident. When the default is
  about to move an *existing* vault's large files out of git, the run prints a
  `NOTICE` saying how many files and bytes, **before** it hashes or uploads anything
  (a preview says "would move"); interrupt the run and use `--no-payload` to keep
  the vault as it was.
- **A plain `git clone` of a payload vault does not contain the large files.** It
  holds the manifest and `.seafile-payload/README.txt`; get the tree back with
  `restore`.
- **The store only grows** until you run `payload gc` (and `--payload-keep`); a run
  that uploaded objects prints how many and how large the store is.
- **How it meets git.** The vault is still an ordinary repository; payload files are simply never staged.
  - *Inside git* a payload snapshot is the small files plus two ordinary blobs, `.seafile-payload/manifest.json` (one line of JSON, sorted keys) and `README.txt`. `git log`, `git show`, `git fsck`, `git gc`, `git repack` and `git clone` work as on any vault; a manifest change shows in `git diff` as one long line, so read it with `git show snapshot:.seafile-payload/manifest.json | python -m json.tool`.
  - *Outside git* the large files are plain files in `<vault path>/payload2/` on the server, each under a name used once and listed by an index the log names. Git never sees them, so `git gc` does not touch them; the helper's `gc` deletes only what `payload gc --payload-delete` took out of use a month before, and nothing else.
  - *A checkout is not a restore.* `git clone`, `git checkout` or `git switch` gives you the manifest, not the files; `restore` is what produces them, and verifies each by SHA-256.
  - *History rewrites need care.* The manifests are what keep objects alive: `git push --force`, `git filter-repo` or deleting a snapshot branch or tag make older manifests unreachable, and a later `payload gc --payload-delete` will then treat their objects as unused.
- **A snapshot costs nothing to keep.** Objects are never overwritten (each is stored under a name used once), so a snapshot is a
  manifest; a renamed or duplicated file uploads nothing.
- **A payload vault cannot take a snapshot without pushing.** The objects must be on the
  server before a commit names them, so `--no-push` is refused on a vault that uses
  payload mode (and `--no-push --no-payload` stages the large files into git history, which
  a later push publishes: the cost payload mode exists to avoid. That run leaves the
  vault's remembered payload setting alone, so the next scheduled push is a payload run
  again). `--dry-run` previews without pushing.
- **`payload verify` audits the newest snapshot only.** Objects that only older or
  tagged snapshots reference are found damaged at restore time, not before.
- **Tags are pins, but only if they are on the remote.** `git tag` in the vault is local;
  push it (`git -C <vault> push <remote> <tag>`) or a retention run on another machine
  does not see it. A pinned snapshot's own objects are kept whatever `--payload-keep`
  says.
- **The manifest is one line of JSON** (so no text filter can alter it): `git diff` and
  `git show` of it are not readable. Use `jq` on the blob.
- **A machine on 0.8.8 or earlier restores a payload vault's git tree only**, without the
  large files and without a warning (it does not know manifests). Restore with 0.9.0 or
  later.
- **A weekly report, never a deletion.** After a run that pushes, the tool prints the
  report-only `payload gc` summary (stored, in use, reclaimable) when none was printed in
  the last 7 days. A
  report that fails is a note, not a failed run, and nothing is deleted without
  `payload gc --payload-delete`.
- **Hashing is parallel too, as far as the disk allows.** A first run over a large tree is hours of `sha256` on one core when the disk could feed several. Once more than 512 MiB must be hashed, the run starts with one file at a time, reads the rate over short windows and doubles the number in flight while it grows by 15% (up to the CPU count, at most 16), with the same patience and the same "best level seen" rule as the uploads: `payload: hashing 120 file(s) (15.0 GiB) with up to 16 parallel hashers, found by measuring`, then `payload: settled on 8 parallel hasher(s) (MiB/s by count: 1: 1381, 2: 2410, 4: 3300, 8: 3350)`. On a spinning disk the search finds that more readers only seek and stays at one. Largest files go first, so the last one in flight is small. The manifest and the hash cache are byte-for-byte what the serial loop writes. `SEAFILE_SNAPSHOT_HASH_WORKERS=N` forces exactly N (`1` is the plain serial loop).
- **Uploads are parallel and verified, and as parallel as the link allows.** The run starts at 3 uploads and doubles while the aggregate rate (bytes per second over ten-second windows) grows by 15%, trying up to 16 and stopping after two levels in a row that did not help; it then settles on the best level it saw and prints `payload: settled on 12 parallel upload(s) (MiB/s by count: 3: 55, 6: 71, 12: 82, 16: 91)`. Two flat steps are allowed because a real server showed a shelf at 3-4 and a 30% rise at 8. A `429`, `502`, `503` or `504` from the server halves the level for the rest of the run and queues the object again (a `Note:` says so); only after that fails twice is it an error. Each object
  goes up under a name used once, is hashed as it is sent, and counts only if the bytes match
  its hash and the server lists it at its size; the whole set is re-checked just before the vault is pushed.
- **Audit it.** `payload verify [N|all]` downloads and hashes a sample, which is the only way to find an object damaged after it was stored.
- **Retention is explicit.** `payload gc` reports what no snapshot references;
  `--payload-delete` takes it out of use and `gc` deletes it a month later;
  `--payload-keep N` lets older snapshots expire (they then cannot be restored). Run it
  from one machine, and set the library's history to keep a few days as a safety net.
  Deleting needs `--vault <your long-lived vault>`, because a snapshot that was never
  pushed would otherwise look unused. If the remote's history was rewritten since the last
  delete run -- a force push, a deleted branch or tag -- or `--payload-keep` would expire
  snapshots, the run refuses until you accept it as the refusal says. On Seafile
  Professional only the library's owner can delete (a folder permission could hide
  snapshots from another account). **A tag is a
  pin:** `git tag keep-2026-q3 <snapshot>` keeps that snapshot's objects whatever
  happens to the branch.
- **What it checks before it starts.** A restore that would not fit the free disk is
  refused before the first download, and so is a restore whose destination volume has less
  than 1 GiB free before the clone (the check asks the nearest existing folder, as the
  destination usually does not exist yet; `--allow-low-disk` overrides both); an upload larger
  than your remaining quota, or into a library this machine syncs, is warned about
  first; a fresh vault is refused when the remote's snapshots use another threshold
  than the default, or a different auto cut-off (repeat that flag, or pass
  `--payload-min-size auto` / `--payload-auto-ratio <theirs>` to switch).
  Every snapshot commit records the tool's version in a `Git-Remote-Seafile:`
  trailer, and a run warns when it builds on a snapshot written by a newer tool.
  The store line and the gc report say when `payload verify` last ran.
- **What it does not do:** no encryption, no delta between versions of one file (a
  changed file is a whole new object; the server shares unchanged blocks), and a
  file's name must be restorable on the volume you restore to (names it cannot hold are
  skipped and reported, git-stored files and payload files alike: Windows' rules on Windows,
  and off Windows whatever the destination is found to refuse by probing it, such as a colon,
  a trailing space or dot or a non-ASCII name on FAT and exFAT; two names that differ only in
  case on a volume that ignores case, and a name the volume stored under another one, are
  reported too (the twin that did land is a limit of the volume, never "a defect in the
  checkout"; a volume that lists names decomposed, as HFS+ does, is not misjudged); the rest of the snapshot is restored and verified; the measurements are in
  `SNAPSHOT.md` section 5).

The specification, the requirements and the review that shaped it are
[PAYLOAD.md](PAYLOAD.md); the measurements are in
[SNAPSHOT.md section 15.1](SNAPSHOT.md).


## 10. Running it on a schedule

A backup that depends on remembering to run it is not one. After the first run by hand -- which
chooses the remote, answers the exclusion question and is remembered by the vault -- a scheduled job
is the bare command from inside the source (or `git seafile-snapshot /path/to/source` from anywhere).

Four things to settle first:

- **Credentials the job can see.** The scheduler runs as a user, often with a smaller environment than
  your shell. The Seafile desktop client's account is found automatically for that same user;
  otherwise run `git-remote-seafile login --store file` as that user (it writes `~/.git-seafile.json`; without
  `--store file` the token goes to git's credential store, which a job may not be able to read), or set
  `SEAFILE_SERVER` and `SEAFILE_TOKEN` in the job.
- **A way to hear about trouble.** Run with `--exit-warnings`: the exit code is `0` for a clean run,
  `1` for a failure and `3` for a run that completed but printed a `Warning:`. Every scheduler below
  shows the last exit code, so "not 0" is the alert. `--json` makes the output one document for a
  log shipper. The warning that a file looks like a credential is said when that set of files is new, not on every
  run, so a tree with a `.env` does not exit `3` for ever.
- **A full path to the command.** A scheduler's `PATH` is short. `uv tool install` and `pipx install`
  put `git-seafile-snapshot` in `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows); in a virtual
  environment it is in `<venv>/bin` (`<venv>\Scripts`). The full path is enough: when `PATH` has no
  `git-remote-seafile`, which git needs to reach Seafile, the tool gives its git commands the one it was
  installed with.
- **Git on the scheduler's `PATH`**, and `git-lfs` beside it when the job also pushes a repository that uses
  Git LFS (`--code-remote`). A git or git-lfs from Homebrew is in `/opt/homebrew/bin` (`/usr/local/bin` on
  an Intel Mac), which cron and launchd do not search: put `PATH=/opt/homebrew/bin:/usr/bin:/bin` on a line
  of its own at the top of the crontab, or under `EnvironmentVariables` in a launchd job.

Once a month is a good moment for `git seafile-snapshot drill`, which downloads the vault once, restores the newest
snapshot into a temporary directory, checks it byte for byte and deletes it.

### Linux and macOS: cron

```cron
# crontab -e: every night at 02:30; the log is the only place output goes
30 2 * * *  cd "$HOME/code/myproject" && "$HOME/.local/bin/git-seafile-snapshot" --exit-warnings >> "$HOME/snapshot-myproject.log" 2>&1
```

cron's `PATH` does not include `~/.local/bin`, hence the full path to the tool. Git itself must be
on cron's `PATH` (`/usr/bin` normally is). To try the job before the night does, run its command the way
cron will, with nothing of your shell's environment:

```bash
env -i HOME="$HOME" PATH=/usr/bin:/bin /bin/sh -c 'cd "$HOME/code/myproject" && "$HOME/.local/bin/git-seafile-snapshot" --exit-warnings'
```

### Linux: a systemd user timer

`~/.config/systemd/user/snapshot-myproject.service`:

```ini
[Unit]
Description=Snapshot myproject to Seafile

[Service]
Type=oneshot
WorkingDirectory=%h/code/myproject
ExecStart=%h/.local/bin/git-seafile-snapshot --exit-warnings
```

`~/.config/systemd/user/snapshot-myproject.timer`:

```ini
[Unit]
Description=Nightly snapshot of myproject

[Timer]
OnCalendar=*-*-* 02:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now snapshot-myproject.timer
systemctl --user status snapshot-myproject.service     # a run that exited 1 or 3 shows as failed
journalctl --user -u snapshot-myproject.service        # its output
```

`Persistent=true` runs a missed snapshot at the next opportunity (the machine was off at 02:30). A user timer runs only
while you are logged on, unless you allow it once with `loginctl enable-linger`.

### Windows: Task Scheduler

From PowerShell, as the user whose Seafile login the job should use:

```powershell
$run     = '/c "cd /d "C:\code\myproject" && "%USERPROFILE%\.local\bin\git-seafile-snapshot.exe" --exit-warnings >> "%USERPROFILE%\snapshot-myproject.log" 2>&1"'
$action  = New-ScheduledTaskAction -Execute cmd.exe -Argument $run
$trigger = New-ScheduledTaskTrigger -Daily -At 2:30am
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName 'Seafile snapshot myproject' -Action $action -Trigger $trigger -Settings $settings
```

`-StartWhenAvailable` runs a missed snapshot when the machine is next on. Without the two battery settings Windows does not
start the task on battery, and stops it when the plug is pulled; without the last one it stops a run after 72 hours, which a
first upload may need. The task runs only while you are logged on. The task's *Last Run Result*
in Task Scheduler is the exit code (`0`, `1` or `3`). The `cmd.exe /c` wrapper exists only to keep a log; without it the
output is discarded. Keep the quotation marks round each path: a user name such as `Ann Lee` puts a space in
`%USERPROFILE%`. (`cmd.exe` removes only the first and the last mark of what follows `/c`.)

Do not point a schedule at a source inside a Seafile-synced folder: the tool refuses it, and
[the Golden Rule](USER_GUIDE.md#2-the-golden-rule-working-tree-placement) says why.
