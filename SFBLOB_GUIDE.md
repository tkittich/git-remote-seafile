# sfblob: User's Guide

Keep files on a Seafile library and get them back, with the names you gave them. Put a folder today, put it again after you changed it, restore any of it, delete it, and take the delete back for a while. Nothing is ever changed in place, so a mistake is a command away from being undone.

> This guide is for 0.12 and later. 0.11's commands are gone; `sfblob upgrade` brings a store made by 0.11 up to date ([section 7](#7-coming-from-011-upgrade), [UPGRADING.md](UPGRADING.md)).

It is for people who keep **their own files** (photos, datasets, documents, backups) on a Seafile library and want them stored and found by name. A reference of 0.11 (`sha256:...`) still fetches its bytes: `sfblob get sha256:... -o PATH`.

## Contents

- [1. Set it up](#1-set-it-up)
- [2. Put, get, list](#2-put-get-list)
- [3. Names](#3-names)
- [4. Delete, undo, and getting space back](#4-delete-undo-and-getting-space-back)
- [5. Is it all right? `status`](#5-is-it-all-right-status)
- [6. A library you share](#6-a-library-you-share)
- [7. Coming from 0.11: `upgrade`](#7-coming-from-011-upgrade), with [Files that have not changed](#files-that-have-not-changed) and [Many small files](#many-small-files)
- [8. Scripts](#8-scripts)
- [9. What to know before you rely on it](#9-what-to-know-before-you-rely-on-it), including [Known limits](#known-limits)
- [10. Commands](#10-commands)
- [When the server says slow down](#when-the-server-says-slow-down)
- [Where this machine keeps its files](#where-this-machine-keeps-its-files)

---

## 1. Set it up

Log in once (the same login as the other tools: `git-remote-seafile login`, or the Seafile desktop client's account). Set the library's history to **at least 14 days** (30 is a good choice): with less, `free` refuses to give space back ([section 4](#4-delete-undo-and-getting-space-back)). Then name a store, a **folder** on a library that you use for this and nothing else:

```
sfblob init seafile://<library>/<folder>
```

`init` checks the login and the folder, names the store after its library (`--store NAME` picks another when you have several), says whether it **made a new, empty store** or **found one that was already there**, and says what to type next. A mistyped folder reads as an empty one, so "a new store" where you expected yours means the address is wrong: `sfblob init --remove --store NAME` (or `init --remove ADDRESS`) forgets it on this machine. Forgetting removes only this machine's record: nothing in the library changes, and the folder `init` made stays there until you delete it in Seafile. `sfblob init` with no address lists the libraries your login can see. If the folder holds a 0.11 store, `init` says so and names the command that makes it readable here ([section 7](#7-coming-from-011-upgrade)).

## 2. Put, get, list

```
sfblob put photos/ notes.txt        # stores what is new; says "already there" when nothing changed
sfblob ls                           # what is stored, newest view
sfblob ls photos                    # one folder
sfblob get photos/2019 -o restore/  # restores it there; without -o, to where it came from (a file outside your home needs -o)
sfblob get photos/a.jpg -o c.jpg    # one file: a path that does not exist yet is the file's new name (end it with / to make a folder)
sfblob get photos/a.jpg --at 2d     # as it was two days ago (an age, a date or a layer id)
```

- `put` writes nothing ("already there") when every file's size, modification time, executable bit and content are unchanged. A file whose time changed is stored again, as a new layer (a nightly job that rewrites its files adds a layer a night, and every cold look at the store reads one more record).
- `put FOLDER` stores the folder **as a whole**: a file you removed from the folder since the last put is no longer in the view. The earlier version is still in the history (`get --at`, `ls --history`). A file you removed with `sfblob delete` is gone from the older versions too: `get --at` leaves it out and says so, and `sfblob undo` brings it back while its wait lasts.
- `--dry-run` shows what would happen and writes nothing. `--exclude PATTERN` leaves files out of a folder put, by the same rules as `git seafile-snapshot`: a bare name is a file or folder of that name at any depth, a path is a prefix, a pattern with `*` or `?` is matched against the whole path (`cache*` is the top only; `*/cache*` any depth), case does not matter, and a leading `/` means the top of the folder being put.
- `get` never overwrites: a file that differs is reported and left; `--overwrite` replaces it. A bare name that is a file in the current folder, not stored, while the store has another file of that name, is refused by `get --overwrite` and by `delete`: run it in the folder the stored one belongs to. Every file it writes is checked against its hash before it is handed over. `get NAME -o DIR --overwrite` is refused too where it would land on that file, and `cat` says which of the two it shows.
- `ls` shows the size and the time of each file; `ls PATH` also says what deleting that file or folder (with its older versions) would free; `ls --history PATH` lists the versions of one path; `ls --deleted` lists what a delete hid and until when `undo` works.

**Folders.** `put` of a folder also records the time of every folder in it and keeps empty folders. `get` makes them and sets the times after everything else, only on folders it made or wrote into; one it cannot set is a `Note:`. A single file put alone does not update its folder's time: put the folder. A change to a folder's time alone (an editor's lock file coming and going is enough) is stored, with no upload.

An ordinary file named `dir` is a file. A trailing slash in a listing marks a folder. A local file in place of a requested folder blocks its restoration even with `--overwrite`. Path deletion acts on files. An empty folder has no files to delete, so a request naming one is refused before any other path in that request is deleted. Folder metadata remains in the store.

## 3. Names

You never type a hash or a library path. A file's name is made from where it is on your machine:

| The file is | Its name | Example |
|---|---|---|
| under your home folder | the path from home, with `/` | `C:\Users\me\docs\a.txt` and `/home/me/docs/a.txt` are both `docs/a.txt` |
| under a folder you made a **root** | `+<root>/` and the path below it | `E:\work\x.bin` is `+work/x.bin` on every machine that has the folder |
| anywhere else | `+abs/` and the drive or first folder | `E:\work\x.bin` is `+abs/e/work/x.bin` |

`sfblob root work E:\work` writes a small `.sfblob` marker file in the folder, so the same folder has the same name on every machine, wherever it is mounted. The marker decides: `sfblob get +work/...` stops when the folder this machine remembers is marked as another root, and `--overwrite` also when it has no marker any more. Nobody's name is in a stored name: a shared library is one namespace, like any shared Seafile folder.

## 4. Delete, undo, and getting space back

```
sfblob delete photos/2019            # hidden now; asks first; --yes to skip the question
sfblob undo photos/2019              # brings it back, until the date `delete` printed
sfblob config                        # the setting of the store
sfblob config wait 14d               # how long a delete can be undone (default 7d, at least 2h)
sfblob free                          # frees the space of deletes whose wait is over (see below)
```

After a delete the tool reads the store again. `deleted` means the file is hidden. `NOT deleted` (exit 1): it is still shown, or another machine stored or brought back a file there while the command ran, which is left alone; look with `sfblob ls` and delete again if you meant that too. `deleted in part` (exit 1): the same of some files of a folder, while the others are hidden; it says until when `undo` brings those back. `it also hides ...` (exit 1): a file that another machine stored or brought back in the meantime is hidden too, and the command to bring it back is printed. `NOT confirmed` (exit 1): the store could not be read back; run `sfblob ls` and delete again if the file is still there.

`delete` frees nothing at once. The files vanish from `ls`, and for the **wait** (7 days by default) `undo` brings them back.

**Only `sfblob free` frees space.** No other command deletes anything from the library. After the wait, `status` says how much is `due to free now`, and `sfblob free` frees it, run after run until nothing is due (it stops after an hour, and says so when more is due: run it again; Ctrl-C any time; a delete the server refuses ends it with exit 1; a run that is cut short is taken over by the next). A script or a scheduled task can run `sfblob free` every day.

A run renames the due objects aside, reads everything again, **brings back any object something now names**, and only then deletes what is left, by exact name. The deleted file goes to the **library's trash**: that is your safety net. The trash lists it by its hash name with a suffix (`<sha>.gc-...`), not by the name you gave it, so do not restore it by hand there: `sfblob get NAME` or `sfblob status --verify` brings it back for you. `get` and `status --verify` look in the trash and restore an object that `free` deleted, and check it against its hash first. An object deleted by hand in the web interface, or as damaged, they do not restore: they say so, and you restore it there (`blobs/<first two letters of the hash>/`), then run `sfblob status --verify --deep`.

**A damaged object, with a good copy of the file on your disk.** `put` says `already there`, because the name and size still match (`sfblob status --verify --deep` is what finds it). Delete the object in the web interface, touch the file (so it is read again), and `put` it again.

For that net to exist, `free` frees nothing unless **all** of these hold, and says which does not:

- the library keeps history for at least the wait plus 7 days, or keeps all of it (a library set to keep no history has no trash to speak of);
- the library's trash answers for your account;
- the library was not restored to an older state in the last 7 days;
- the run's own check of its work finds nothing wrong (an object that something still names is never freed).

The owner of the library can empty the trash or shorten its history later, and the tool cannot see or stop that. Your quota comes back as soon as the object is deleted from the store, not when Seafile expires the history (measured on Seafile CE and Professional 13.0.29, with full history and with none); the server's disk may keep the bytes in its trash until the history lets go.

## 5. Is it all right? `status`

```
sfblob status                 # every store of this machine: how it is and what to do next
sfblob status --verify        # is every stored object listed at its size? (names and sizes only, no bytes read)
sfblob status --verify --deep # re-reads the bytes from the server and hashes them
sfblob status --verify --deep --subset 3/30   # a big store: only the 3rd of 30 parts (by hash), so day K of N covers every object once
sfblob status --repair        # only when `status` or an error tells you to (below); asks first, --yes skips the questions
```

Plain `--verify` compares the listing with the records: it finds an object that is missing or has another size. It does **not** read any bytes, so an object damaged without a change of size passes it; only `--deep` finds that.

`status` never stops on several stores. It prints the next command to type when something needs doing. After the library was restored to an older state on purpose (a Seafile "restore"), `status --accept-revert` tells this machine to forget the layers it had seen.

**`status --repair`** does three things, and asks first: it records a damaged or gone layer as lost, it removes records that cannot be read (never one of a later version), and it stops counting puts that were killed and landed too late, so that `free` can go on. It refuses on a store that was copied.

**A lost or damaged layer.** Each put is one record, a *layer*. When one is damaged, or one that later puts are built on is gone, look in the library's history and
trash first: put back as it was, the layer is read again. Otherwise `sfblob status --repair` asks once, records the layer as lost (and deletes a damaged file), and the
store works again, with two costs for as long as the layer is not back:

- files and deletions that only it held are not there, so an older version of a file may show (`ls` and `get` warn);
- **nothing is freed.** To get the space back, make a new store and put what you want to keep.
- a `delete` made meanwhile also covers files under those names that only the lost layer holds: once it is back, `free` may free them.

A git-remote-seafile without this feature reads such a store as written by a newer version: it neither writes to it nor frees from it.

A damaged layer is recorded even when nothing is built on it (the newest put, say): put those files again. A layer only this machine remembers is not offered: that is what a library put back on purpose looks like (`--accept-revert`). A file that is not the tool's, such as
`desktop.ini` under `layers/` or `deletes/`, only stops freeing: delete it in the library's web interface (one whose name carries a record's id is a copy of it: do not delete it, rename it back).
Two limits: a damaged record that only dismissed late puts, or a put that itself landed too late, stops freeing like any other; and if the file holding a `lost` record
is damaged too, restore it from the library's history before `free` (the repair warns).
An `undo` is written twice, so one damaged copy changes nothing. If both are damaged (or the only one, from an earlier version), the delete applies again once the
repair removes them: run `undo` again before `free`.

## 6. A library you share

**Only the library's owner frees bytes.** On Seafile CE an account with a read-write share can `put`, `delete` and `get`, but the library's history length and trash listing answer only the owner, so `free` from that account says the history length is unknown and frees nothing (that is the safe answer); run it from the owner's account. On Seafile Professional a non-owner is refused writes, and a department (group-owned) library is refused with its reason.

Seafile's own sharing decides who may do what: an account with read-only permission can `get` and `ls`, and is refused every write with the owner's name and what to do. Everyone who uses the store sees one namespace; the newest write wins and the history keeps both. A `put` that replaces the newest version another account wrote says whose it was. To keep yours apart, `init` a folder of your own in the library (`seafile://lib/alice`). On Seafile Professional a non-owner is refused writes (a folder permission could hide objects from it); shared writing is a Community Edition case today.

## 7. Coming from 0.11: `upgrade`

A 0.11 store holds objects and **pins** (lists of hashes), and no names. `sfblob upgrade` makes it readable here:

Before it stops 0.11 from writing, `upgrade` copies the store's folder beside itself (`<store>.pre-0.12`), checks every file, and says how to go back: point 0.11 at the copy, or rename the folders. Delete the copy when you are satisfied: it counts against the quota. `--no-backup` skips it.

```
sfblob upgrade --dry-run            # what would be named
sfblob upgrade                      # writes the names
sfblob upgrade --record blobs.txt   # names files from a 0.11 record file (repeat the option)
sfblob ls migrated
```

For each pin there is a folder `migrated/<pin>/`, and the objects no pin holds go to `migrated/_unpinned/`, so nothing you stored becomes garbage because of the migration. Names come from a record file you point to, else from this machine's put log, else they are `sha256-<12 hex>`. 0.11 kept neither times nor the executable bit: every migrated file has the time of the migration and is not executable. Pins that name an object the store does not hold (0.11 allowed it) are listed. **It frees nothing and changes no object or pin. It does close the store to 0.11 writers:** when everything is named, `upgrade` locks the store, and from then on a 0.11 client can read it (`get`, `ls`, `verify`) but `put`, `pin` and `unpin` are refused. Stop 0.11 machines writing to it first. This cannot be skipped: 0.11 files are referred to from outside the store (your record files), so **nothing is ever freed from a store 0.11 may still write to**. **While the store has a pin, `free` frees nothing**: a pin keeps files for 0.11 clients that the new commands cannot weigh. When no 0.11 machine uses the store any more, stop everything else that writes to it, run `sfblob upgrade --forget-pins`, and wait until it ends. The names `upgrade` made keep the files. An ordinary second upgrade without `--forget-pins` writes nothing unless a pin changed, and a file you deleted from `migrated/` comes back if a pin still names it.

## Files that have not changed

`put` remembers the hash of every file it read. When nothing you name has changed it reads none of them again (when something has, each file is read once, to check what is named). A file counts as
unchanged while its size, modification time, executable bit, inode, device and change time are the same (the rules payload mode uses: a very recent file, a
FAT or exFAT volume and a network share are read again). `sfblob put --rehash` reads everything.
Use it for files a program changes through a memory map (some databases, numpy's `memmap`): on Windows such a change may leave size and time as they were, and `put` then takes the file for unchanged.

A `put` that takes more than a few seconds says on standard error what it is doing. Ctrl-C ends it with exit `130`: run the same command again, what was stored is kept.

## Many small files

A `put` of many small files sends them several to a request through a temporary folder, `staging/`, in the store, then moves them into place; `get` and the other commands fetch many small files as
zip archives. Anything that cannot be proved this way goes one file at a time, as before. `staging/` is removed when the put ends. If a put is killed it stays: `status` shows it and its size, and
`sfblob free` removes it once it is about eight days old. Batches are used for eight or more absent files under 1 MiB. A proxy that refuses a large request (HTTP 413) gets smaller
ones; if batches still do not work, `put` says so and goes one file at a time. A batch that was interrupted can leave a numbered copy (`<hash> (1)`) in `blobs/`; `free` sets such a copy aside under a name of its own and deletes it once the object under its own name is proved, and says how many it freed or kept.

| Variable | What it does |
|---|---|
| `SFBLOB_NO_BATCH=1` | `put` uploads one file at a time |
| `SFBLOB_NO_ZIP=1` | nothing is fetched as a zip archive (over plain http this also turns batched upload off) |
| `SFBLOB_WORKERS=N` | exactly N requests or uploads at once (`1`: one by one); unset, the number is found at run time: at most 4 for writes and large uploads, 8 for listings and zip reads |

A `NO_` switch is on for any value but empty, `0`, `false` and `no`.

## When the server says slow down

Seafile limits an account to 3,000 requests a minute across all its machines (a setting an administrator can raise in seahub's `REST_FRAMEWORK` throttle rates). Past it the server answers 429; the tool waits as long as the server asks (each wait is at most 10 seconds; a read keeps trying for about a minute and a half in all, a write for about half a minute) and tries again, so a large first look at a store on a new machine is slower, not broken. A cold machine fetches the records it has not seen by zip, many to a request; later looks use the local cache and cost a handful.

## Where this machine keeps its files

Two kinds, in the places your operating system keeps them, under a folder called `git-remote-seafile`: **config** (the list of stores and your named roots: small, worth backing up) and **cache** (records and objects that can be fetched again: disposable, can be large, not worth backing up). `sfblob status` ends with where both are.

| | config | cache |
|---|---|---|
| Windows | `%APPDATA%\git-remote-seafile` | `%LOCALAPPDATA%\git-remote-seafile` |
| macOS | `~/Library/Application Support/git-remote-seafile` | `~/Library/Caches/git-remote-seafile` |
| Linux, WSL | `~/.config/git-remote-seafile` (or `$XDG_CONFIG_HOME`) | `~/.cache/git-remote-seafile` (or `$XDG_CACHE_HOME`) |

`SFBLOB_STORE=NAME` picks the store where `--store` is not typed; `SFBLOB_CACHE=DIR` moves the folder of fetched objects alone.

`GIT_REMOTE_SEAFILE_HOME=DIR` puts both under `DIR` (as `config/` and `cache/`); `GIT_REMOTE_SEAFILE_CONFIG_DIR` and `GIT_REMOTE_SEAFILE_CACHE_DIR` move one kind. Your login is not here: it is `SEAFILE_TOKEN`, else `~/.git-seafile.json`, else the Seafile desktop client's account, else git's credential store, where `git-remote-seafile login` puts it (asked before the desktop client on a machine where you ran `login`). The store's own setting (`wait`) is not on the machine at all: it is a record in the library. A machine that used an earlier 0.12 build has its config copied once from the old `sfblob` folder (the old folder is left as it was).

## 8. Scripts

Every command of this guide takes `--json` and prints one document with `"schema": 1` and `"ok": true|false` (false whenever the exit code is not 0); a refusal has `code`, `reason` and `hint`, and `lines` when something was printed before it (what was already done is there). Exit codes: `0` done, `1` refused or failed (the hint is a command that works; a server error answers `1` too), `2` a mistake on the command line (it prints no document, except for a `--dry-run` a command does not have), `3` the network could not be reached or dropped the connection (run the same command again), `4` part of a `get` or an `undo` could not be done, or a name-based read used incomplete history.

If a layer, deletion or undo record cannot be read and no valid copy supplies it, `ls`, `get` and `cat` warn that the view is incomplete. An older version may appear, a deleted file may reappear, or a stored name may be missing. A file can match its digest and still be an older version. Check `sfblob status` before relying on these results. The same caution applies to a record from a newer format or a layer missing from the current history that the cache or a child layer identifies. Accepting an intentional revert clears local observations. It cannot restore a missing parent. If cleanup reports numbered copies, keep them. A file of the right size can still be corrupt. Check the stored bytes with `sfblob status --verify --deep`.

An otherwise successful partial read exits 4. JSON includes `"ok": false` and `"view_incomplete": true`. Refusals and transport failures keep their own exit codes. `cat` and `get -o -` keep warnings on standard error. For recovery, use `get PATH -o DIR` with a new folder. An incomplete view blocks `get --overwrite`. An explicit `sha256:` lookup requests particular bytes and does not use the name history.

## 9. What to know before you rely on it

- **Nothing is freed until you say so** (`sfblob free`), and not before the wait has passed and the history guard is satisfied.
- **The trash is the net, and it is Seafile's.** If someone empties it, or the history is shortened, a freed object is gone.
- **A busy trash.** The server lists a library's trash 50 items a page, newest first, for every folder together; bringing an object back reads up to 10,000 of the newest items. An object deleted longer ago than that is still in the server's trash (the owner can restore it on the web), but `get` may say the bytes are gone.
- **Clocks.** Every deadline is measured with the server's listed times plus a one-hour margin, not your machine's clock.
- **Names.** Names are stored normalised (NFC); a tree with decomposed (NFD) names is stored under the composed names and is found by either spelling (tested on Linux and Windows files; a real Mac has not been tried), and `get` of a path over 260 characters works on Windows (`put` of one has not been tried).
- **One store is one folder.** Do not point two stores at one folder, or a store at a vault or a git remote.

### Known limits

- A store copied by upload or sync loses its timestamps, and `free` then refuses. The guard cannot see every such copy: a store made before this version with no history to speak of, or a re-upload of only a few of the newest records, may pass. Do not copy a store by hand; use the library's own history.

What the tool does not do, or does only within bounds. Where a number is given it was measured on a Seafile CE 13.0.29 container on a fast local disk; a real server will be slower.

**Speed and scale**
- **Freeing space is done in runs of 120 seconds.** A run quarantines and deletes about 500 to 1,000 objects, whatever their size (a rename and a delete do not touch the bytes); `sfblob free` runs them back to back, so a delete of 50,000 files takes about 100 runs. There is no background daemon: a store nobody runs `free` on keeps everything.
- **Putting many files takes a while.** Even in batches, every fan-out folder is a few requests and commits: 600 small files took about 30 to 40 seconds (150 one at a time).
- **The first look on a new machine reads every record** (by zip where it can); there is no index or compacted snapshot yet. Memory is about 170 MiB at 500,000 entries.
- **Records are never compacted.** Layers and delete records are write-once and stay; the history only grows.
- **Seafile limits an account to 3,000 requests a minute**, shared by all its machines. A big job is slowed to that rate, not stopped.
- **Bringing an object back from the trash** reads only the newest 10,000 deleted items.
- **Very large files:** uploads were tried to 5 GiB; much larger files are untried.
- **One `put` has 24 hours.** A `put` that takes longer starts again, and stores nothing if someone else put or deleted one of those names meanwhile (it says so); `free` elsewhere may delete what it uploaded in between: put a very large tree in several parts.

**Who can free space**
- **Only the library's owner frees bytes.** On Seafile CE an account with a read-write share can `put`, `delete` and `get`, but nothing is ever freed from that account. On Seafile Professional a non-owner is refused writes, and department (group-owned) libraries are refused.
- Encrypted libraries are not offered.

**How safe a delete is**
- A delete record or a setting removed by hand in the web interface is not noticed: the deleted file is listed again, and the wait is 7 days again. Restore the file from the library's trash.
- The safety net is Seafile's own trash. Its owner can empty it or shorten the history, and the tool cannot see or stop that.
- Nothing is freed unless the library keeps history for at least the wait plus 7 days, or all of it.
- A library restored from the web interface blocks freeing for a week.
- The wait is at least 2 hours, and the undo window is an hour shorter than the wait. Space comes back when you run `free` after the date `delete` printed.
- Every deadline rests on the server's listed times; a server whose clock steps by more than the one-hour margin can free early or late.
- A consistent lagging replica is the hardest case. When the tool cannot confirm what it wrote it says so (`not confirmed`, `NOT confirmed`) rather than guessing.
- A put listed in the same second as a delete cannot be told from a stale read, so the delete says `NOT confirmed`.
- Two machines working at once are covered by soak tests, kill sweeps and a race probe, not proved for every interleaving.
- Only format version 1 is written; a store written by a newer version is read-only.

**What is stored**
- Whole files, by content hash. A changed file is uploaded whole again and counts in full against the quota. The server's disk grows by less: it stores files in blocks (8 MiB by default) and keeps one copy of equal blocks, so a byte changed in place or appended adds one block or less, while a byte inserted near the start shifts every block and adds the whole file (measured on Seafile CE 13.0).
- No `mv`: a rename is a delete and a put of the same bytes, which uploads nothing.
- Only the modification time and the executable bit are kept: no permissions, owners, ACLs or extended attributes. Symlinks and special files are skipped.
- Windows-hostile names (`CON`, `a:b`) are stored but cannot be restored on Windows. A name that ends in a dot or a blank (made by WSL or on a share) cannot be opened on Windows: `put` there refuses it and names the `--exclude` that leaves it out. `get` there does not write it, nor a name Windows takes for another file's short name (`LONGFI~1.TXT`): `-o` puts the copy elsewhere.
- Names that differ only in case have not been tried on a real case-folding volume (empty folders are kept and tested).

**Where it was tried**
- Seafile CE and Professional 13.0.29, and one real server on 13.0.30; other versions are untried.
- Windows is exercised. The Linux and WSL paths and macOS are tested only as code, with no real run yet.

## 10. Commands

| Command | What it does |
|---|---|
| `init [ADDRESS]` | name a store on this machine; no address lists the libraries (`--remove` forgets it here) |
| `root NAME [FOLDER]` | make a folder a root: one name on every machine (`--dry-run` validates path and conflicts without writing; `--remove` forgets it here) |
| `put PATH...` | store files and folders (`--exclude`, `--dry-run`, `--rehash`) |
| `get PATH...` | restore (`-o DIR`, `--overwrite`, `--at ID\|AGE\|DATE`); `get NAME -o -` or `cat NAME` writes one file to standard output |
| `ls [PATH]` | list (`--history`, `--deleted`, `--at`) |
| `delete [PATH...]` | hide now, free after the wait (`--at ID` removes one layer; `--yes`) |
| `undo [PATH...]` | bring back what `delete` hid (`--at ID`) |
| `free` | free the space of what is deleted and past its wait: the only command that does |
| `status` | how every store is (`--verify`, `--deep`, `--subset K/N`, `--repair`, `--accept-revert`) |
| `config [NAME [VALUE]]` | `wait` |
| `upgrade` | name what a 0.11 store holds (`--record FILE`, `--dry-run`, `--name-all` to name every object nothing names yet, when the last naming pass did not finish) |

Common options, before or after the command: `--store NAME`, `--json`, `--dry-run`.

## Whose files `get` puts in your folders

On a library several accounts write to, `sfblob get .` (the whole of home) restores **only your own files** in place; what another account wrote goes under `~/<store>-from-<account>/`, and the `get` says how many files. `sfblob get NAME` (a folder or a root you name) puts another account's files in place too (so `get docs` gives you everyone's `docs`), except under a dot name or a startup, profile or program folder, and a loose file at the top of home you did not name: those go under `~/<store>-from-<account>/`. Another account's file is never made runnable. `sfblob get` also refuses to write a stored `.sfblob` root marker. `-o DIR` puts everything where you say. Nothing is stored on your machine for this: it is worked out from the store each time. See `LIMITATIONS.md` (S1) for what is left open.
