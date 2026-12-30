# Operations Runbook

Recovery procedures for a Seafile-hosted Git repository that is not behaving. Each section states
the symptom, what it means, and what to do — in that order, because the temptation with a stuck
repository is to reach for a fix before knowing which failure it is.

Every command below is read-only unless it says otherwise. Nothing here requires deleting a library. (This page is for format 2, 0.12 and later. For a repository still in the old format, `git-remote-seafile upgrade <url>` first; the 0.10 runbook is in the 0.10 release's files.)

**Companion documents**: [DESIGN.md](DESIGN.md) (why the protocol behaves this way),
[SECURITY.md](SECURITY.md) (credentials), [USER_GUIDE.md](USER_GUIDE.md) (normal usage).

---

## 0. Start Here: Two Diagnostics

Run these before changing anything. They separate a credential problem from a safety-guard problem
from a repository problem, which is most of the work.

```bash
# Can the helper authenticate, and to which server and user?
git-remote-seafile doctor

# Would a push to this URL be allowed, and why not?  Can the remote be read and written?
git-remote-seafile doctor seafile://code/myproject
```

`doctor` resolving a *different server than you expected* is the most common cause of a
confusing failure — see [SECURITY.md](SECURITY.md) on credential precedence. Note that
`SEAFILE_TOKEN` is ignored unless `SEAFILE_SERVER` is also set; a CI job that exports only the token
will fail here with a message saying so.

---

## 1. A Push Was Not Accepted

**Symptom.** `error <dst> ...`, or `log entry N was sent and could not be read back`.

The repository is a log of write-once entries (see [DESIGN.md](DESIGN.md)); a push counts only when its entry reads back as its own bytes. Three things you may see:

- **`fetch first` / `non-fast-forward` / `stale info`** — normal Git. Someone pushed to that branch. `git pull`, merge, push again.
- **`other writers took the next log entry N times in a row`** or **`other machines changed the repository N times while its files were looked at`** — several machines write at this moment. A lost race is tried again by itself, so this is rare. Nothing was changed: run the command again.
- **`... could not be read back ...: the change may or may not have been made`** — the write or its read-back failed (a server error, a dropped connection). Run the same command again: it looks at the log and either finds its own entry (and says so) or makes the change. Nothing needs cleaning up; stray uploads are swept by `gc`.

No lock exists, so there is nothing to release. `lock-status` and `unlock` were removed in 0.12.

**`this repository is in the old format ... run 'git-remote-seafile upgrade <url>'`** — the repository was written by 0.11 or earlier. Update every machine that uses it first, then run `upgrade <url>` once. See [UPGRADING.md](UPGRADING.md). Fetch and clone of an old-format repository still work.

**An `upgrade` that stopped part way.** Run the same command again: it continues from where it stopped. Until it finishes, older versions may already be locked out, so finish it rather than leaving it. With `--all`, one repository that fails does not stop the others; the run names it at the end.

**Going back after an `upgrade`.** The folder as it was is at `<name>.pre-0.12` in the same library (with a number, `.pre-0.12-2`, when an earlier run was stopped: only a copy that holds `UPGRADE-BACKUP.txt` is complete); the steps are in [UPGRADING.md](UPGRADING.md#taking-an-upgrade-back). What was pushed after the upgrade is not in that copy.

**`the upgrade copies N bytes inside the library and the quota has M free`** — nothing was locked or changed. Free quota (or delete an earlier `.pre-0.12` copy you no longer need), or use `--no-backup` and accept that only the library's history can take the upgrade back.

**`safety check failed`** — the pre-flight guardrails refused. The message names the check:
- **Trap 1**: the working tree is inside a synced library *and* shares the path with the remote. Move the working tree out of the synced folder, or push elsewhere.
- **Trap 2**: the destination is inside a synced library but the subfolder is not listed in `seafile-ignore.txt`. Add it at the **library root**, with no leading dot on the filename.

> **HTTP 404 on `/api2/...` for a server you can open in a browser** is almost always a Seafile served under a path (`https://host/seafile/`). Set `SEAFILE_SERVER` to the prefixed URL; `git-remote-seafile doctor` prints the server it resolved. See [USER_GUIDE.md](USER_GUIDE.md) section 7.1.

> **HTTP 403 saying `This account may not ... here` (read, see, write)** is a permission: the account has the library but not this folder. On Seafile Professional a folder permission applies to everything below it. Push somewhere the account may write, or have the library owner change the permission.

---

## 2. The Repository Was Put Back to an Earlier State

**An unreadable final log entry needs a different recovery procedure** (below: *The newest log entry cannot be read*). The last upload might have stopped early, or a change that succeeded might have been damaged later; the history of that one file tells which. Stop writers and cleanup. Keep the library, local clones and backup copies intact. Do not delete, edit or renumber log files. Rollback acceptance cannot resolve this condition.

If an earlier state is readable, only inspect its refs with `git ls-remote <url>` from outside any Git repository. Expect a warning. Fetch and clone both stop because a partial listing can cause Git to prune local refs. Compare the listing with independent records of expected refs and check payload and LFS contents separately. Restore a verified library backup as a unit or rebuild into a separate repository from a complete independent copy. Verify a new restore before switching users. With no readable prefix, use the independent copies directly.

**Symptom.** A fetch, pull or push says the repository `was put back to an earlier state` (or replaced, or its folder is gone), naming the entry this clone has seen and the newest one now.

Linked worktrees share one observation file and lock in the common Git directory. Only a 0.12 release candidate wrote a record in a linked worktree. If one is newer than or conflicts with the common record, the command names the file. Compare the clone with `git ls-remote <url>`, run outside any repository (inside, it is refused the same way). Rename the file (keep it). It may hold the records of several remotes, so run `git fetch --no-prune` for each of them before anything that prunes; a plain `git fetch` or `git pull` prunes if `fetch.prune` is set. Keep local-only commits and tags separately. Do not run a pruning fetch concurrently with a push or another local ref update. A change after the helper's final observation can still race with Git.

**Cause.** Each clone remembers the newest log entry it has seen (`.git/seafile-log-seen.json`) and will not take an older state silently: a folder restored from a backup or from the library's history, a folder moved or renamed, or a library recreated looks exactly like this. Nothing was fetched and no branch was pruned.

**What to do.**

1. Find out why. Restored on purpose? Moved (then `git remote set-url <name> <new url>`)? Deleted by mistake (restore it from the library's history in the web UI)?
2. If the earlier state is what you want: `git-remote-seafile doctor <url> --accept-rollback` in each clone, then fetch. Run it in the folder the refusal names: for a snapshot that is the vault's folder, not the source folder. Anywhere else it changes nothing and exits 1.
3. A clone whose newer commits were lost with the rollback still has them: push again after accepting.

A path that has no log at all (a new, empty path) is an empty repository to a clone that never saw it, and the same path to a clone that did is this refusal.

### The newest log entry cannot be read

**Symptom.** Fetch, clone and push are refused with `unreadable final log entry N`. An older state is not served to git, because git prunes from what it is shown. A clone that had already seen entry N says so; that is this damage, not a repository that was put back, and `--accept-rollback` does not apply.

**What to do.** Stop everyone writing, and change or delete nothing in the library. **First open the history of that one file** in the web interface (the message gives its path, like `log/0/0000000003`). A log entry is written once, so an earlier version means it was damaged afterwards: restore that version, run the command again, and nothing is lost. No earlier version means the upload may have stopped part way. Then, if a backup holds the repository as it was, restore that. Otherwise recover what is readable into a new repository:

1. In an empty folder outside any repository, list the last readable state (it warns that it is older):

       git ls-remote <url> > refs.txt

2. In the web interface, download the repository's `objects/pack2` folder (it arrives as a zip; unpack it). If the server will not zip a folder that large, download the files one by one or with a sync client.
3. Make an empty repository. Add `--object-format=sha256` if the ids in `refs.txt` are 64 characters long.

       git init --bare recovered.git

4. Copy every `.pack` file from the download into `recovered.git/objects/pack`, and index each one:

       git --git-dir=recovered.git index-pack recovered.git/objects/pack/<name>.pack

   A pack left half-uploaded fails here: move it out and go on. Step 5 refuses an id that is missing. Quote a name with spaces.

5. For each line of `refs.txt` that names a `refs/...` and does not end in `^{}`, set a ref under `refs/recovered/`. For `refs/heads/main`:

       git --git-dir=recovered.git update-ref refs/recovered/heads/main <id>

6. Look for what the listing lacks:

       git --git-dir=recovered.git fsck --full --no-reflogs

   A `dangling commit` may be the push whose entry was damaged, or something deleted on purpose. Read it (`git --git-dir=recovered.git log <id>`) before giving it a name.
7. **Ask everyone who uses the repository before publishing.** The listing is the state before the last push: if that push deleted a branch or tag or rewrote one, the old state is back and nothing dangles. Their clones, and the last writer's, are the best record of what was lost. To add a lost push, set its ref with `update-ref` as in step 5.
8. Push what is right to a **new** path, leave the damaged one as it is, and point every clone at the new address (`git remote set-url`). All branches and tags:

       git --git-dir=recovered.git push <new url> "refs/recovered/heads/*:refs/heads/*" "refs/recovered/tags/*:refs/tags/*"

   Compare `git ls-remote <new url>` with `refs.txt`.

Limits:

- With no readable entry there are no names, only dangling commits.
- Git LFS files are stored separately (`lfs/`): the push above does not carry them. An ordinary clone holds only the versions it has checked out: collect the rest (`git lfs fetch --all`, or the `lfs/` folder itself) before the old folder is given up, then `git lfs push --all <remote>` from that clone.
- A snapshot vault with large files (`payload2/`): the push is refused, because the new path has none of them. Keep `recovered.git` and the old folder, and start a new vault at the new path with `git seafile-snapshot` from the source folder, giving every `--exclude` and other option again (a new vault knows none). For an older version, `git --git-dir=recovered.git show <commit>:.seafile-payload/manifest.json` gives each file's SHA-256, and its name in `payload2/` begins with it.

---

## 3. Damaged or Missing Packs

**Symptom.** `fatal: bad object <sha>`, `N packfile(s) the log names are missing or the wrong size` (a `[FAIL]` of `doctor`), or a clone, fetch or push that names the `repair` command.

**First look in the library's web interface.** What was deleted is in the library's **trash**; what was overwritten has an earlier version in that file's **history**. Restored there, everything is as it was and there is nothing to repair. If `repair` ran before, run it once more after restoring. Two things to know:

- The trash does not list a deleted **folder** once a folder of that name exists again. A command here that would make one again over files it does not have stops and says so (two exceptions: a Git LFS upload makes `lfs/`, and `doctor` makes `objects/pack`), but another program or a person may have made one. Then open the library's **history**, view the snapshot from before the deletion, and restore from there what is missing. A folder restored onto one that exists comes back as `name (1)`, so restore what is inside it.
- History and trash last as long as the library's history setting says.

Otherwise:

```bash
git-remote-seafile repair seafile://code/myproject --dry-run   # say what it would do
git-remote-seafile repair seafile://code/myproject
```

`repair` only **adds** to the log: a pack that is missing, the wrong size or does not hash to its record is taken out of use (listed as *damaged*, kept, never deleted by `gc`), and refs that can no longer be read to the end are reported by name. It never deletes a file and never rewrites history. What a retired packfile still holds (until `gc` forgets it, which it does not while a branch is recorded as broken) is taken back without any clone, also what an upgrade replaced; otherwise run `repair` inside a clone that has the objects (`git fsck --full` there proves it): what is missing is uploaded under a new name. If it ends with `Not repaired:`, that clone lacks them too: run `git fetch` in it and the same command again if it says so, else the same command in another clone.

**Pushing the branch again does not help.** The log still names the branch at the same commit, so git answers `Everything up-to-date` and sends nothing.

---

## 4. Stray Uploads, Old Files and Conflict Copies

- **Uploads that no log entry names** (a push that died before its entry) are harmless and swept by `gc` after 90 days. Do not delete them by hand while pushes may be running.
- **Files from `upgrade`** (the old refs folder renamed `refs.pre2-...`, old packs) wait in a retired list for 30 days and are removed by `gc`.
- **Do not edit the repository folder by hand**, and do not delete `refs/heads/UPGRADED do not delete (...)`, `objects/pack/pack-da39a3...` or `.git-lock.d/000...json`: they keep old versions out of an upgraded repository.
- **Conflict copies** (`... (SFConflict user date)`): two writers wrote one name. In format 2 every name is written once; a copy means something outside this version wrote there (an old version, a sync client, the web UI). `doctor <url>` lists every copy under the repository. Decide which file is right, delete the copy in the web UI, and tell the other writer to stop. Copies inside the log folder: a copy of an entry is ignored; the entry itself decides.
- **Numbered copies** (`name (1)`): left by a create that was sent twice or lost a race. Delete the extra in the web UI.

---

## 5. `gc` Reported a Failure

**Symptom.** `git-remote-seafile gc` (with or without `--full`) printed an error and exited `1`.

`gc` writes the log entry first and deletes after, so a failed run leaves the repository whole and usable. Re-run it. Typical causes:

- **Not enough scratch space**: `gc` checked and stopped before downloading. Point `TMPDIR` (or `TEMP`/`TMP` on Windows) at a larger volume.
- **`a retired list could not be read, so nothing was forgotten or swept in this run`**: the reason follows. If the server answered badly, run it again later; if it says so every time, run `doctor <url>`, which names a damaged list and the `repair` command.
- **A git command timed out**: section 8.

---

## 6. The server refuses large uploads (HTTP 413)

**Symptom.** `Warning: the server refused an upload of N MiB (HTTP 413)` (or `the connection was closed`),
then smaller uploads, then `Notice: this push went through in packs of at most ...`.

A reverse proxy in front of Seafile limits the request body (nginx's `client_max_body_size`) and a
pack is bigger. The push copes: it leaves what that attempt uploaded (a later `gc` sweeps it), rebuilds with a cap half the
size and tries again, up to six times, and after a 413 it keeps four fifths of the cap that worked as
`remote.<name>.seafilegcmaxpackmib` in that repository (per remote, so a second remote keeps its own
cap). Nothing to do.

To choose the number yourself for every repository, set it globally to about four fifths of the
proxy's limit in MiB:

```bash
git config --global seafile.gcmaxpackmib 76
```

If the push still fails after six tries, the limit is below 4 MiB or the failure is not a size
limit: read the error it ends with, or raise `client_max_body_size` (a limit below 128 MiB also
refuses the chunks of a file of 1 GiB or more). If the process was killed while it cleaned up, an
orphan `.idx` may remain; section 4 covers it.

---

## 7. The Server's History Setting

Restoring a file or folder from the library's history is safe: clones notice an earlier state (section 2). The server's history keeps deleted packs for its retention window; `gc` never deletes a pack a branch reaches. `doctor <url>` shows the history setting and `--set-history DAYS` changes it (owner or admin). See [USER_GUIDE.md](USER_GUIDE.md) section 8.0.1 on why a short window is a risk only for what `gc` and `--payload-delete` remove.

---

## 8. A git Command Timed Out (`seafile.gittimeout`)

**Symptom.** The push, fetch or `gc` fails with a message naming the command and a number of seconds:

```text
git pack-objects ... did not finish within 300s and was killed.
git repack -a -d ... did not finish within 300s; aborting.
```

A cut-short `cat-file --batch-check` is not fatal and shows up as a warning instead:

```text
Warning: git cat-file --batch-check did not finish within 300s; assuming no objects are present.
```

**Cause.** Every git subprocess the helper starts is bounded by a wall-clock ceiling, 300 seconds by
default. The bound exists because a git child can hang in two ways that never resolve on their own: a
wedged `index-pack` or `repack` — and a credential-helper prompt on a machine with
nobody at the keyboard.

Five minutes is generous for an ordinary repository and too short for a large one. A first push of a
few GB, an `index-pack` of one large downloaded pack, and a full `repack -a -d` during manual `gc` all
routinely exceed it. Plain `gc` moves only the small packs, so it rarely reaches the
ceiling; when any of these does, the failure is deterministic (the same repository stops at the same point every
time).

**Fix: raise the ceiling.** It is deliberately *not* a per-repository setting, because a repository
that could raise the ceiling could remove the protection it provides. Set it from a scope the
repository cannot reach — the environment, for a single command:

```bash
SEAFILE_GIT_TIMEOUT=1800 git push seafile://code/myproject
```

or the system or global git config, to make it stick for the machine:

```bash
git config --global seafile.gittimeout 1800
```

A repository-local `git config seafile.gittimeout …` is ignored on purpose, and a value that is not a
positive number is refused with a warning, so the default is kept rather than silently becoming a
zero-second ceiling. To see what is in effect:

```bash
echo "$SEAFILE_GIT_TIMEOUT"                  # empty when unset
git config --global --get seafile.gittimeout # exits 1 when unset
```

**If it still times out.** Raise it again before suspecting corruption: the operation is not failing,
it is being cut short. But a run that outlasts even a raised ceiling twice in a row is more likely to
be a wedged child than a slow one — stop retrying, capture the evidence listed under *Escalating*,
and open an issue rather than raising the number a third time.

---

## 9. Escalating

If a repository is unreadable and the procedures above did not identify the cause, capture the
following before opening an issue — it is the difference between a diagnosis and a guess:

- the output of `git-remote-seafile version`,
- the output of `git-remote-seafile doctor <url>` (login, how the URL was interpreted, safety checks, a write probe) for the affected URL — 
- the full `stderr` from the failing command, including any `Warning:` lines,
- a listing of the repository's `log/`, `objects/pack2/` and `lists2/` from the Seafile
  Web UI,
- the operating system and the Python version (`python -V`).

**Do not paste a token.** If a command echoed one, redact it before posting.
