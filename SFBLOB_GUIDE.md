# sfblob: User's Guide (0.12)

Keep files on a Seafile library and get them back, with the names you gave them. Put a folder today, put it again after you changed it, restore any of it, delete it, and take the delete back for a while. Nothing is ever changed in place, so a mistake is a command away from being undone.

> **Status.** This guide is for the commands of 0.12 (`init root put get ls delete undo status config migrate`). Until the release switch they run as `python -m git_remote_seafile.blob.overlay_cli ...`; after it, as `sfblob ...`, and 0.11's commands live under `sfblob raw ...` (they are described in [BLOB_GUIDE.md](BLOB_GUIDE.md)).

It is for people who keep **their own files** (photos, datasets, documents, backups) on a Seafile library and want them stored and found by name, not by hash. If you want a reference (`sha256:...`) that you put in git, use the 0.11 commands under `sfblob raw`.

## Contents

- [1. Set it up](#1-set-it-up)
- [2. Put, get, list](#2-put-get-list)
- [3. Names](#3-names)
- [4. Delete, undo, and getting space back](#4-delete-undo-and-getting-space-back)
- [5. Is it all right? `status`](#5-is-it-all-right-status)
- [6. A library you share](#6-a-library-you-share)
- [7. Coming from 0.11: `migrate`](#7-coming-from-011-migrate)
- [8. Scripts, and 0.11's commands](#8-scripts-and-011s-commands)
- [9. What to know before you rely on it](#9-what-to-know-before-you-rely-on-it)
- [10. Commands](#10-commands)
- [When the server says slow down](#when-the-server-says-slow-down)
- [Where this machine keeps its files](#where-this-machine-keeps-its-files)

---

## 1. Set it up

Log in once (the same login as the other tools: `git-remote-seafile login`, or the Seafile desktop client's account). Then name a store, a **folder** on a library that you use for this and nothing else:

```
sfblob init seafile://<library>/<folder>
```

`init` checks the login and the folder, names the store after its library (`--store NAME` picks another when you have several), and says what to type next. `sfblob init` with no address lists the libraries your login can see. If the folder holds a 0.11 store, `init` says so and names the command that makes it readable here ([section 7](#7-coming-from-011-migrate)).

## 2. Put, get, list

```
sfblob put photos/ notes.txt        # stores what is new; says "already there" when nothing changed
sfblob ls                           # what is stored, newest view
sfblob ls photos                    # one folder
sfblob get photos/2019 -o restore/  # restores it there; without -o, to where it came from (a file outside your home needs -o)
sfblob get a.jpg -o copy.jpg        # one file: a path that does not exist yet is the file's new name (end it with / to make a folder)
sfblob get photos/a.jpg --at 2d     # as it was two days ago (an age, a date or a layer id)
```

- `put` writes nothing ("already there") when every file's size, modification time, executable bit and content are unchanged. A file whose time changed is stored again, as a new layer (a nightly job that rewrites its files adds a layer a night, and every cold look at the store reads one more record).
- `put FOLDER` stores the folder **as a whole**: a file you removed from the folder since the last put is no longer in the view. The earlier version is still in the history (`get --at`, `ls --history`).
- `--dry-run` shows what would happen and writes nothing. `--exclude PATTERN` leaves files out of a folder put.
- `get` never overwrites: a file that differs is reported and left; `--overwrite` replaces it. Every file it writes is checked against its hash before it is handed over.
- `ls PATH --long` adds the time of each entry and, for a folder, what deleting it (with its older versions) would free; `ls --history PATH` lists the versions of one path; `ls --deleted` lists what a delete hid and until when `undo` works.

## 3. Names

You never type a hash or a library path. A file's name is made from where it is on your machine:

| The file is | Its name | Example |
|---|---|---|
| under your home folder | the path from home, with `/` | `C:\Users\me\docs\a.txt` and `/home/me/docs/a.txt` are both `docs/a.txt` |
| under a folder you made a **root** | `+<root>/` and the path below it | `E:\work\x.bin` is `+work/x.bin` on every machine that has the folder |
| anywhere else | `+abs/` and the drive or first folder | `E:\work\x.bin` is `+abs/e/work/x.bin` |

`sfblob root work E:\work` writes a small `.sfblob` marker file in the folder, so the same folder has the same name on every machine, wherever it is mounted. Nobody's name is in a stored name: a shared library is one namespace, like any shared Seafile folder.

## 4. Delete, undo, and getting space back

```
sfblob delete photos/2019            # hidden now; asks first; --yes to skip the question (it reads the store again and says `deleted` only when the path is hidden; if not, `NOT deleted` and exit 1)
sfblob undo photos/2019              # brings it back, until the date `delete` printed
sfblob config                        # the two settings of the store
sfblob config wait 14d               # how long a delete can be undone (default 7d, at least 2h)
sfblob config housekeeping auto      # free the bytes after the wait (see below)
```

`delete` frees nothing at once. The files vanish from `ls`, and for the **wait** (7 days by default) `undo` brings them back. After that the bytes may be freed, if you let the store free them.

**Housekeeping frees the bytes.** It is a setting of the store (`sfblob config housekeeping ...`), the same on every machine:

| Value | What a run does |
|---|---|
| `off` | nothing |
| `report-only` (the default) | nothing runs by itself and nothing is freed; `status` says what would be due (`due to free now`) |
| `tombstone` | also renames the due objects to `<sha>.gc-<run>` and deletes nothing: a way to watch that nothing needs to be brought back |
| `auto` | also deletes them |

In `tombstone` and `auto`, a run happens by itself at the end of a `put` or `delete`, and from a plain `status` (not `ls`, which only reads), about once a day (a day less an hour since the last run), on any machine that can write. So a delete you walk away from is freed by the first run after its date: with the 7-day default that is the next time you run `status`; with a short wait (the 2-hour minimum) it can be up to a day after the date `delete` printed, because the last run was less than a day ago. A run renames the due objects aside, reads everything again, **brings back any object something now names**, and only then deletes what is left, by exact name. The deleted file goes to the **library's trash**: that is your safety net. The trash lists it by its hash name (`<sha>.gc-<run>`), not by the name you gave it, so do not restore it by hand there: `sfblob get NAME` or `sfblob status --verify` brings it back for you. `get` and `status --verify` look in the trash and restore an object that went missing, and check it against its hash first.

For that net to exist, housekeeping frees nothing unless **all** of these hold, and says which does not:

- the library keeps history for at least the wait plus 7 days, or keeps all of it (a library set to keep no history has no trash to speak of);
- the library's trash answers for your account;
- the library was not restored to an older state in the last 7 days;
- the run's own check of its work finds nothing wrong (an object that something still names is never freed).

The owner of the library can empty the trash or shorten its history later, and the tool cannot see or stop that. Your quota comes back as soon as the object is deleted from the store, not when Seafile expires the history (measured on Seafile CE and Professional 13.0.29, with full history and with none); the server's disk may keep the bytes in its trash until the history lets go.

**Suggested first use on a store you care about:** leave it on `report-only` for a few days and read the `due to free now` line of `status`; set `tombstone` for a week: a run that did something prints a `housekeeping` line, and it says `brought back N` when it found an object that something still names, which should stay at nothing (`status` always shows when the last run was and what is still due); then set `auto`.

## 5. Is it all right? `status`

```
sfblob status                 # every store of this machine: how it is and what to do next
sfblob status --verify        # reads the store and says what is missing or damaged
sfblob status --verify --deep # re-reads the bytes from the server and hashes them
sfblob status --verify --deep --subset 3/30   # a big store: only the 3rd of 30 parts (by hash), so day K of N covers every object once
sfblob status --repair        # removes records that cannot be read (--yes to skip the question)
```

`status` never stops on several stores. It prints the next command to type when something needs doing. After the library was restored to an older state on purpose (a Seafile "restore"), `status --accept-revert` tells this machine to forget the layers it had seen.

## 6. A library you share

**Only the library's owner frees bytes.** On Seafile CE an account with a read-write share can `put`, `delete` and `get`, but the library's history length and trash listing answer only the owner, so housekeeping from that account says the history length is unknown and frees nothing (that is the safe answer); run it from the owner's account. On Seafile Professional a non-owner is refused writes, and a department (group-owned) library is refused with its reason.

Seafile's own sharing decides who may do what: an account with read-only permission can `get` and `ls`, and is refused every write with the owner's name and what to do. Everyone who uses the store sees one namespace; the newest write wins and the history keeps both. A `put` that replaces the newest version another account wrote says whose it was. To keep yours apart, `init` a folder of your own in the library (`seafile://lib/alice`). On Seafile Professional a non-owner is refused writes (a folder permission could hide objects from it); shared writing is a Community Edition case today.

## 7. Coming from 0.11: `migrate`

A 0.11 store holds objects and **pins** (lists of hashes), and no names. `sfblob migrate` makes it readable here:

```
sfblob migrate --dry-run            # what would be named
sfblob migrate                      # writes the names
sfblob migrate --record blobs.txt   # names files from a 0.11 record file (repeat the option)
sfblob ls migrated
```

For each pin there is a folder `migrated/<pin>/`, and the objects no pin holds go to `migrated/_unpinned/`, so nothing you stored becomes garbage because of the migration. Names come from a record file you point to, else from this machine's put log, else they are `sha256-<12 hex>`. 0.11 kept neither times nor the executable bit: every migrated file has the time of the migration and is not executable. Pins that name an object the store does not hold (0.11 allowed it) are listed. **It changes nothing and frees nothing:** the pins and the marker are not touched, so a 0.11 client can still `put --pin` into the store. A second run writes nothing unless a pin changed; a file you deleted from `migrated/` comes back if a pin still names it.

### A snapshot of a git vault's payload

The snapshot tool's payload vaults keep their files as objects with the same names and bytes as this store's. `migrate` can name them without downloading anything:

```
sfblob migrate --from-payload-vault seafile://LIBRARY/VAULT --dry-run   # what would be copied, and what it costs in quota
sfblob migrate --from-payload-vault seafile://LIBRARY/VAULT              # copies on the server, names the files under payload/VAULT/
sfblob migrate --from-payload-vault seafile://LIBRARY/VAULT --snapshot REV --name backup
```

The vault must be in the store's own library (a server-side copy works inside one library). Seafile counts a copy against the account's quota in full, though the disk shares the blocks; `--dry-run` says how much before anything starts. The vault is never changed or freed from. A file the vault's own `payload gc` pruned is reported and not named; a file the snapshot keeps in git rather than in the payload is not here. Run again, it copies only what is missing, and the folder holds the newest snapshot's names. `--name` is one folder name (no `/`). Every name is checked before anything is copied; a copy that does not finish names nothing, exits `1` and leaves an earlier snapshot's names as they were. Every file gets the time of the migration and is not executable (the manifest's times and modes are not carried over yet).

## When the server says slow down

Seafile limits an account to 3,000 requests a minute across all its machines (a setting an administrator can raise in seahub's `REST_FRAMEWORK` throttle rates). Past it the server answers 429; the tool waits as long as the server asks (each wait is at most 10 seconds; a read keeps trying for about a minute and a half in all, a write for about half a minute) and tries again, so a large first look at a store on a new machine is slower, not broken. A cold machine pays a few requests (three or four in the measured cases) for each record it has not seen; later looks use the local cache and cost a handful.

## Where this machine keeps its files

Two kinds, in the places your operating system keeps them, under a folder called `git-remote-seafile`: **config** (the list of stores and your named roots: small, worth backing up) and **cache** (records and objects that can be fetched again: disposable, can be large, not worth backing up). `sfblob status --paths` prints both.

| | config | cache |
|---|---|---|
| Windows | `%APPDATA%\git-remote-seafile` | `%LOCALAPPDATA%\git-remote-seafile` |
| macOS | `~/Library/Application Support/git-remote-seafile` | `~/Library/Caches/git-remote-seafile` |
| Linux, WSL | `~/.config/git-remote-seafile` (or `$XDG_CONFIG_HOME`) | `~/.cache/git-remote-seafile` (or `$XDG_CACHE_HOME`) |

`GIT_REMOTE_SEAFILE_HOME=DIR` puts both under `DIR` (as `config/` and `cache/`); `GIT_REMOTE_SEAFILE_CONFIG_DIR` and `GIT_REMOTE_SEAFILE_CACHE_DIR` move one kind. Your login is not here: it is `SEAFILE_TOKEN`, else `~/.git-seafile.json`, else the Seafile desktop client's account. The store's own settings (`wait`, `housekeeping`) are not on the machine at all: they are records in the library. A machine that used an earlier 0.12 build has its config copied once from the old `sfblob` folder (the old folder is left as it was).

## 8. Scripts, and 0.11's commands

0.11's commands (`path`, `cat`, `exists`, `stat`, `pin`, `unpin`, `gc`, `verify`, `usage`, `log`, `cache`, `payload-record`, and 0.11's own `put`, `get`, `ls`, `init`, `status`) live under `sfblob raw ...`: `sfblob raw pin ...`. Every command of this guide takes `--json` and prints one document with `"schema": 1` and `"ok": true|false` (false whenever the exit code is not 0); a refusal has `code`, `reason` and `hint`. Exit codes: `0` done, `1` refused or failed (the hint is a command that works; a server error answers `1` too), `2` a mistake on the command line (it prints no document), `3` the network could not be reached or dropped the connection (run the same command again), `4` part of a `get` or an `undo` could not be done. A command that cannot be sure does nothing and says why.

## 9. What to know before you rely on it

- **Nothing is freed until you say so** (`housekeeping auto`), and not before the wait has passed and the history guard is satisfied.
- **The trash is the net, and it is Seafile's.** If someone empties it, or the history is shortened, a freed object is gone.
- **A busy trash.** The server lists a library's trash 50 items a page, newest first, for every folder together; bringing an object back reads up to 10,000 of the newest items. An object deleted longer ago than that is still in the server's trash (the owner can restore it on the web), but `get` may say the bytes are gone.
- **Clocks.** Every deadline is measured with the server's listed times plus a one-hour margin, not your machine's clock.
- **Very large libraries.** One housekeeping run lists the folders it needs; its cost on a library with 100,000 objects has not been measured.
- **Names.** Names are stored normalised (NFC); a tree with decomposed (NFD) names is stored under the composed names and is found by either spelling (tested on Linux and Windows files; a real Mac has not been tried), and `get` of a path over 260 characters works on Windows (`put` of one has not been tried).
- **One store is one folder.** Do not point two stores at one folder, or a store at a vault or a git remote.

## 10. Commands

| Command | What it does |
|---|---|
| `init [ADDRESS]` | name a store on this machine; no address lists the libraries |
| `root NAME [FOLDER]` | make a folder a root: one name on every machine (`--remove` forgets it here) |
| `put PATH...` | store files and folders (`--exclude`, `--dry-run`) |
| `get PATH...` | restore (`-o DIR`, `--overwrite`, `--at ID\|AGE\|DATE`) |
| `ls [PATH]` | list (`--long`, `--history`, `--deleted`, `--at`) |
| `delete [PATH...]` | hide now, free after the wait (`--at ID` removes one layer; `--yes`) |
| `undo [PATH...]` | bring back what `delete` hid (`--at ID`) |
| `status` | how every store is (`--verify`, `--deep`, `--subset K/N`, `--repair`, `--accept-revert`, `--paths`) |
| `config [NAME [VALUE]]` | `housekeeping` and `wait` |
| `migrate` | name what a 0.11 store holds (`--record FILE`, `--dry-run`), or a payload vault's snapshot (`--from-payload-vault URL`, `--snapshot REV`, `--name NAME`, `--yes`) |

Common options: `--store NAME`, `--json`, `--dry-run`.
