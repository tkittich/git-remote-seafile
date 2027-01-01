# git-remote-seafile User's Guide

`git-remote-seafile` is a transparent Git remote helper that allows you to use any private Seafile server (Community Edition or Professional) as an authentic Git remote.

> [!TIP]
> **Jump right in:** [§5 Installation](#5-installation) → [§6 Authentication](#6-authentication--configuration) → [§8 Daily Workflows](#8-daily-workflows) (or keep reading for why it works this way and the Golden Rule).

**Contents**

1. [Why `git-remote-seafile`?](#1-why-git-remote-seafile)
2. [The Golden Rule: Working Tree Placement](#2-the-golden-rule-working-tree-placement)
3. [Comparison With "Move Code Out + Git Remotes"](#3-comparison-with-move-code-out--git-remotes)
4. [Alternative Workarounds and Why They Fail](#4-alternative-workarounds-and-why-they-fail)
5. [Installation](#5-installation)
6. [Authentication & Configuration](#6-authentication--configuration)
7. [URL Syntax](#7-url-syntax)
8. [Daily Workflows](#8-daily-workflows)
9. [Concurrency & Conflict Prevention](#9-concurrency--conflict-prevention)
10. [Cleaning Up (`git-remote-seafile gc`)](#10-cleaning-up-git-remote-seafile-gc)
11. [Git LFS (Large File Storage) Integration](#11-git-lfs-large-file-storage-integration)
12. [Several Users at Once](#12-several-users-at-once)
13. [Desktop Integration & Path Helper](#13-desktop-integration--path-helper)
14. [Troubleshooting & Diagnostics](#14-troubleshooting--diagnostics)
15. [Whole-Tree Snapshots (`git seafile-snapshot`)](#15-whole-tree-snapshots-git-seafile-snapshot)
16. [Acknowledgments & Inspirations](#16-acknowledgments--inspirations)
17. [AI Disclosure & Authorship](#17-ai-disclosure--authorship)

Other guides: [SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md) (whole-tree snapshots), [SFBLOB_GUIDE.md](SFBLOB_GUIDE.md) (your own files by name, with undo), [AUTOMATION.md](AUTOMATION.md) (running it from cron, CI or an AI agent: the exit-code and `--json` contract, and what an agent may run without asking), [UPGRADING.md](UPGRADING.md) (what changes between releases), [RUNBOOK.md](RUNBOOK.md) (recovery), [SECURITY.md](SECURITY.md) (credentials and threat model).

---

## 1. Why `git-remote-seafile`?

Traditionally, developers tried to share code across machines with Seafile by putting their active working folder directly inside a folder mapped to a Seafile library (e.g. `C:\Users\<username>\Seafile\...` or a synced folder).

This causes severe issues:
- **Client Thrashing**: A single `git commit` touches 15+ files inside `.git/` in milliseconds, triggering continuous 65 MB index re-commit cycles in the desktop client (sometimes 1,500+ cycles a day).
- **Lock Contention**: Ephemeral locks like `.git/index.lock` get synced to other computers, freezing local Git operations.
- **Conflict Storms**: When two machines edit code, Seafile creates hundreds of `(SFConflict ...)` files instead of merging.

### How `git-remote-seafile` Solves This
`git-remote-seafile` bypasses the desktop sync client entirely:
- Your working repository lives anywhere on your disk (outside synced libraries).
- It communicates directly with the **Seafile Web API v2** (`/api2/`) over HTTP/HTTPS.
- Commits are bundled into native Git packfiles (`.pack` and `.idx`) before upload. Each push transfers only **1–2 files** regardless of commit count.
- The desktop sync daemon never scans, indexes, or touches `.git/`.

---

## 2. The Golden Rule: Working Tree Placement

> [!CAUTION]
> ### CRITICAL: Never Store Your Working Repository Inside a Synced Seafile Folder!
> 
> Even when using `git-remote-seafile`, your local working repository (the directory where you edit files and where `.git/` resides) **MUST NOT** be placed inside any directory synced by the Seafile desktop client (such as `C:\Users\<username>\Seafile\...`, `~/Seafile/...`, or any folder mapped to a library in the desktop client).
> 
> Instead, keep your working repository in a standard, **un-synced** directory on your drive (e.g., `C:\code\myproject`, `C:\Projects\myproject`, or `~/code/myproject`).
> 
> *(Note: If your personal `Documents` folder is **not** synced by Seafile, it is completely safe to use. The requirement is simply that the Seafile desktop sync client must not be watching or syncing that directory).*

### 2.1 The Architectural Distinction

To understand why this rule is absolute, examine how the two architectures operate:

#### ❌ The Flawed Architecture (Working Tree Stored in a Synced Folder)
```
[Local Disk]
C:\path\to\synced-seafile-folder\myproject\   <-- Synced Library Folder
  ├── src/
  └── .git/                                  <-- Seafile Desktop Client watches every file change!
        ├── index.lock                       <-- Synced to other machines, freezing Git operations!
        └── objects/                         <-- 15+ files touched per commit = 1,500+ re-index cycles/day!
```

When your active repository sits inside a synced library, the Seafile desktop client registers operating system filesystem notifications (`ReadDirectoryChangesW` on Windows, `inotify` on Linux, `FSEvents` on macOS). Every time you run `git commit`, `git checkout`, or compile code, the client immediately scrambles to scan, checksum, and upload your internal `.git/` files. This causes:
1. **Endless Churn**: 1,500+ full library re-commit cycles per day, pegging CPU and disk I/O.
2. **Cross-Machine Freezes**: Ephemeral lock files like `.git/index.lock` sync to your other computers, blocking Git with `fatal: Unable to create '.git/index.lock': File exists`.
3. **Conflict File Explosions**: Switching branches touches hundreds of files at once. If another machine is even slightly delayed in syncing, Seafile creates destructive `(SFConflict ...)` copies across your entire project.

#### ✅ The Correct Architecture (git-remote-seafile)
```
[Local Disk (Unsynced)]
C:\code\myproject\                    <-- Seafile Client NEVER touches this!
  ├── src/
  └── .git/                          <-- Git operates at native NVMe/SSD speed with zero daemon overhead.

      │ git push origin main
      ▼ (HTTP/HTTPS REST API v2)
[Seafile Server]
https://seafile.example.com
  └── Library: code
        └── /myproject/               <-- Clean, bare Git packfiles and a log stored on the server!
```

With `git-remote-seafile`, your local repository operates completely free of cloud sync daemons. When you run `git push`, the helper bundles your commits into compressed Git packfiles and transfers them directly to your Seafile server over HTTP/HTTPS Web API v2 (`/api2/`)—exactly like pushing to GitHub or GitLab.

### 2.2 Step-by-Step: Migrating an Existing Synced Project

If you currently have a project inside a Seafile-synced directory, follow these steps to migrate it safely:

1. **Pause or finish sync**: In the Seafile desktop client, ensure the library is done syncing, or right-click the library and select **Disable auto sync**. On your other computers, let the sync finish too and commit what is not committed: step 7 removes the synced folder there.
2. **Move the project folder out**: Move the entire project folder to an unsynced location:
   - **Windows (PowerShell)**:
     ```powershell
     Move-Item "C:\path\to\synced-folder\myproject" "C:\code\myproject"
     ```
   - **Linux / macOS**:
     ```bash
     mv ~/Seafile/code/myproject ~/code/myproject
     ```
3. **Create or designate your remote library on Seafile**:
   - **Option A (Recommended)**: Log in to the Seafile Web UI (e.g. `https://seafile.example.com`), click **New Library**, and choose any name you like (such as `code`, `git-repos`, or `projects`). In our examples, we use `code`. **Do NOT sync this library** in your Seafile desktop client applet. (Or let `git-remote-seafile doctor seafile://code/myproject --create-library` make it, [section 6](#first-use-check-doctor); you still leave it unsynced.)
   - **Option B (Using existing synced library, e.g. `Documents`)**: If you prefer keeping the bare remote inside an existing synced library, store it under an ignored subfolder (such as `seafile-git/`, `git-vault/`, or any folder name of your choice) and add that subfolder name to `<library-root>/seafile-ignore.txt` **before** pushing. *(Note: `seafile-ignore.txt` only works at the library root and only on files that have never been synced yet).*
4. **Navigate to the new location**:
   ```bash
   cd C:/code/myproject  # or cd ~/code/myproject
   ```
5. **Set the Seafile remote URL**:
   ```bash
   git remote remove origin  # if origin pointed to old sync location

   # Option A (Dedicated unsynced library):
   git remote add origin seafile://code/myproject

   # Option B (Ignored subfolder in synced library, e.g. seafile-git/):
   # git remote add origin seafile://Documents/seafile-git/myproject
   ```
6. **Push your branches**:
   ```bash
   git push -u origin --all
   git push origin --tags
   ```
   Stashes and files git ignores (`.env`) are not in a push: they are only in the folder you moved.
7. **Re-enable sync**, only after the push succeeded: turning sync on again deletes the project's old folder from the library **and from your other synced computers**. On those, `git clone` the project outside the synced folder. In your Seafile desktop client, re-enable auto sync. Your active working files and `.git/` folder are now completely isolated from sync interference!

### 2.3 Two Supported Architecture Workflows

Depending on your library organization, two safe workflows are supported:

#### Workflow A (Recommended): Dedicated Unsynced Library
Create a dedicated library on your Seafile server with any name you like (such as `code`, `git-repos`, or `projects`) that is **never synced** to your local desktop client:
- **Local working tree**: `C:\code\myproject` or `D:\Dev\myproject` (outside synced libraries)
- **Remote destination**: `seafile://code/myproject`
- **Advantages**: Complete physical and logical separation. Zero chance of desktop client sync collisions or disk reflection.

#### Workflow B: Ignored Subfolder in a Synced Library (e.g. `seafile-git/`)
If you prefer keeping remote repositories within an existing synced library (such as `Documents`), or your local working tree is inside an ignored subfolder like `Documents/code/myproject`:
1. Store remote repositories under an ignored subfolder (we suggest **`seafile-git/`**, but any name such as `git-vault/` or `git-remotes/` works):
   ```bash
   git remote add origin seafile://Documents/seafile-git/myproject
   ```
2. Add the subfolder name (e.g. `seafile-git/`) to `seafile-ignore.txt` at the root of the synced library (`<library-root>/seafile-ignore.txt`).

> [!WARNING]
> **Two Critical Traps of `seafile-ignore.txt`**:
> 1. **Root Library Only**: `seafile-ignore.txt` **must** be placed directly in the root directory of the synced library (e.g. `<library-root>/seafile-ignore.txt`). Unlike Git's `.gitignore`, placing `seafile-ignore.txt` in a subfolder (such as `Documents/seafile-git/seafile-ignore.txt`) is silently ignored by the Seafile desktop client daemon!
> 2. **Never-Synced Files Only (No Retroactive Ignore)**: As documented in the official Seafile manual, `seafile-ignore.txt` **only affects files and folders that have never been synced**. If the subfolder or files were already synced to the server or local disk prior to adding the ignore rule, Seafile will continue syncing them regardless! Adding ignore rules does *not* untrack or delete already-synced files. (If this happens, you must delete the folder locally and remotely or un-sync and re-sync the entire library).
> 
> **Why Workflow A is Recommended**: This is why **Workflow A (Dedicated Unsynced Library)** is strongly recommended over Workflow B. An unsynced library bypasses all `seafile-ignore.txt` limitations, root placement requirements, and retroactive sync traps entirely.

> [!NOTE]
> **Is `seafile-git/` mandatory?**
> **No.** The folder name `seafile-git/` is not mandatory or hardcoded in `git-remote-seafile`. You can name this subfolder whatever you prefer (e.g. `git-vault/`, `my-remotes/`, `remote-repos/`). Any subfolder works as long as it is listed in `<library-root>/seafile-ignore.txt` so the Seafile desktop client does not sync it.
> 
> We suggest `seafile-git/` in our examples as an explicit, descriptive convention rather than dot-prefixed names like `.git-remotes` (which resemble Git internal plumbing and can confuse developers and tooling).

### 2.4 Automated Pre-Flight Safety Guardrails

`git-remote-seafile` includes built-in automated pre-flight checks that inspect your local Seafile desktop client configuration (`repo.db`) and active Git working tree to protect you from common misconfigurations:

#### 🛡️ Trap 1: Working Tree & Remote Path Collision (Hard Block)
- **The Hazard**: Setting your remote URL to the exact same library path as your local working tree (e.g., local code at `C:\Users\<username>\Documents\code\myproject` and remote at `seafile://Documents/code/myproject`).
- **The Consequence**: Pushing uploads bare Git packfiles and refs (`objects/pack2/`, `log/`) to the server. The desktop sync client would see these files on the server and download them directly into your working copy, corrupting your index, spraying bare packfiles across your project, and creating sync conflicts.
- **The Guardrail**: The helper detects the collision between your local working tree and the remote destination and **aborts the push immediately**, suggesting either an unsynced library or an ignored subfolder (`seafile-git/`).

#### 🛡️ Trap 2: Download Reflection in Synced Library (Hard Block)
- **The Hazard**: Pushing to a remote path inside an actively synced library when that subfolder is NOT ignored in `seafile-ignore.txt` (e.g., remote is `seafile://Documents/seafile-git/myproject` but `seafile-git/` is missing from `seafile-ignore.txt`).
- **The Consequence**: Every push uploads packfiles to Seafile server; seconds later, your desktop client detects them on the server and downloads them back down to your local drive. This wastes disk space, network bandwidth, and triggers CPU churn.
- **The Guardrail**: The helper parses `seafile-ignore.txt` at the library root. If the remote path is not explicitly ignored, it **aborts the push and displays exact instructions** on how to add the folder to `seafile-ignore.txt`.
  > [!IMPORTANT]
  > **Remember the Two Rules of `seafile-ignore.txt`**:
  > - **Must be placed at the library root**: It must be `<library-root>/seafile-ignore.txt`, not inside a subfolder.
  > - **Must be configured before first sync**: It only ignores never-synced files. If the subfolder was already synced by the desktop client, the ignore rule has no effect retroactively.

#### 🛡️ Guardrails Also Cover Clone and Fetch
A `git clone` writes a whole repository into the target directory, so the same collisions matter there — and they used to go unchecked, because the guardrails only ran on push. `git clone seafile://Documents/code/myproject` executed from inside the synced `Documents/` library would download packfiles straight into the synced tree and start the reflection cycle described above.

Trap 1 therefore blocks clone and fetch as well. Trap 2 stays push-only **by design**: it guards against *uploading* into a synced folder, and a fetch uploads nothing.

> [!NOTE]
> During `git clone` the helper runs in the *parent* of the directory being created, which is not yet a Git repository, so Git cannot name a working tree for it. Git therefore exports `GIT_DIR` pointing at the destination repository it just created, and the guard checks **that directory** — so cloning into a synced library is blocked even when you run the clone from somewhere else entirely:
> ```bash
> cd C:\somewhere\else
> git clone seafile://Documents/code/myproject D:\Seafile\Documents\code\myproject   # blocked
> ```
> The guard relies on `GIT_DIR`, which Git sets for every helper it spawns; only exotic invocations that suppress it can slip past, and the advice stands regardless: never keep working repositories inside synced libraries.

#### 🛡️ Library Root Pollution Protection
- A URL that names no path means `git-repo`, never the library root, so a push cannot scatter bare objects and refs across the top level of a library. (As a backstop the helper also refuses a destination that resolves to the root, with `Cannot use the library root '/' as a Git remote destination.`; no URL you can type reaches it.)
- Note what *is* allowed: a URL with no path is not the root. `seafile://Documents` and `seafile://Documents/` both default to the `git-repo` subfolder (see §7), which is a normal destination. No URL reaches the bare root: a path that normalises away, such as `seafile://Documents/%2F`, falls back to `git-repo` rather than to `/`.

#### 🛡️ Library Typo Detection & Suggestions
- If you misspell a library name in the remote URL (e.g. `seafile://docment/myproject`), the helper queries available libraries on the server and provides fuzzy-matched suggestions (`Did you mean: Documents?`).

#### 🔍 Pre-Flight Verification via CLI
You can test any remote URL against your local environment before pushing:
```bash
git-remote-seafile doctor seafile://Documents/seafile-git/myproject
```

#### ⚙️ CI and headless machines
In automated CI runners or headless servers without a local desktop client, the safety checks pass automatically. They cannot be switched off: the `SEAFILE_SKIP_SAFETY_CHECKS` variable of earlier versions does nothing since 0.12 except print a warning that says so.

---

## 3. Comparison With "Move Code Out + Git Remotes"

How this helper compares with pushing to GitHub/GitLab/Gitea, and a decision guide for which to use, is in [ALTERNATIVES.md](ALTERNATIVES.md). Short version: use a Git forge for collaboration features; use this helper when the code must stay on infrastructure you control and the Seafile server is already where your data lives. The two combine (dual remote, §8.5).

## 4. Alternative Workarounds and Why They Fail

The six alternatives people reach for first — a live working tree in a synced folder, pausing sync, `seafile-ignore.txt`, generic cloud sync, bundles in synced folders and bare repositories in synced folders — are analysed in [ALTERNATIVES.md](ALTERNATIVES.md). None of them removes the underlying conflict between a sync daemon and Git's file churn (§2); this helper does by keeping the working tree out of the synced folder.

## 5. Installation

### Requirements
- Python 3.10+
- Git 2.20+
- A Seafile server, Community Edition or Professional. **Tested against both
  editions of 13.0**: the real-server suite runs in CI against throwaway CE and
  Pro 13.0.29 containers (pinned by digest; weekly, and before every release), and
  passed by hand against both before that (2026-11-06). It
  covers a second account under each Pro folder permission, group-shared and group-owned libraries,
  and two accounts pushing first to one path at once. The two editions answer
  some requests differently (a file read under a missing folder is 404 on CE,
  403 or a 500 page on Pro); the helper handles both. Older servers are not
  tested; `git-remote-seafile doctor` checks a destination before you push.
- [`requests`](https://pypi.org/project/requests/) **2.32.4 or newer** — a
  security floor rather than a feature one. `pip install` resolves it for you;
  the number matters if you are pinning dependencies by hand or packaging this
  tool for a distribution. See [SECURITY.md](SECURITY.md#the-dependency-floor)
  for the three credential-handling CVEs behind it.

> [!NOTE]
> **Two features raise the floor above 2.20.** The number above is the ordinary
> SHA-1 case. A **SHA-256 repository needs Git 2.29+**: `object-format`
> negotiation is what lets the helper name the format of the refs it lists, and
> `gc` on such a remote initialises its scratch repository with
> `--object-format=sha256` for the same reason. And the **snapshot tool's
> `--exclude` / `--default-excludes` need Git 2.25+** (see [SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md)), because it
> stages through `--pathspec-from-file`; without exclusions it stages with a
> plain `git add`, where 2.20 is enough.

### Recommended: an isolated tool install
`uv` and `pipx` each install the package into its own environment and put `git-remote-seafile` and `git-seafile-snapshot` on your `PATH`, which is where Git has to find the helper:
```bash
uv tool install git+https://github.com/tkittich/git-remote-seafile.git
# or
pipx install git+https://github.com/tkittich/git-remote-seafile.git
```
To upgrade, repeat the command with `--force`. Then run `git-remote-seafile doctor` to check the login. The two sections below install from a checkout, for development.

### Windows Installation
1. Clone or download `git-remote-seafile`:
   ```powershell
   git clone https://github.com/tkittich/git-remote-seafile.git
   cd git-remote-seafile
   pip install -e .
   ```
2. Ensure the generated executable `git-remote-seafile.exe` is in your `PATH` (e.g. in your Python `Scripts\` folder or your personal `bin\` folder).

### Linux & macOS Installation
```bash
git clone https://github.com/tkittich/git-remote-seafile.git
cd git-remote-seafile
pip install -e .
```
Ensure `~/.local/bin` (or your Python bin path) is in your `$PATH`.

### Upgrading & Version Compatibility

Upgrade by reinstalling (no state is stored outside your libraries); a repository made by an earlier version then needs `git-remote-seafile upgrade <url>` once ([UPGRADING.md](UPGRADING.md)):

```bash
# installed with uv or pipx: repeat the install command with --force
uv tool install --force git+https://github.com/tkittich/git-remote-seafile.git

# installed from a checkout:
cd /path/to/your/checkout
git pull
pip install -e .
```

What may change for you in each release (newest first) is in **[UPGRADING.md](UPGRADING.md)**. Moving from `0.12` to `0.13` is a plain reinstall with no repository `upgrade` step (only check `UPGRADING.md` if snapshot scripts used removed flags). The repository format changed in 0.12 and needs that one `upgrade` per repository from 0.11 or earlier. `upgrade` first copies the folder inside the library, which is the way back ([UPGRADING.md](UPGRADING.md#taking-an-upgrade-back)). With several repositories in one library, `upgrade seafile://<library> --all` does them all ([UPGRADING.md](UPGRADING.md#upgrading-a-whole-library)).

- **Older lock protocols are gone.** From 0.12 onward there is no lock at all (section 12). After `upgrade` two files are left for older versions only, a ticket in `.git-lock.d/` and a `.git-lock.json`: they are what keeps those versions out, so do not delete them. A push of this version writes them again if they go missing.

After `upgrade`, an older version refuses the repository (the fence: a marker file and a ticket it cannot get past), and none from 0.5 on can damage it. Its message blames the server and not the version; update every machine first, then upgrade once.

---

## 6. Authentication & Configuration

`git-remote-seafile` resolves authentication automatically through three fallback tiers:

### Method A: Zero-Config (Desktop & Terminal Client Auto-Discovery)
If you run Seafile on your machine, `git-remote-seafile` automatically detects your active login token:
- **Windows**: `%USERPROFILE%/Seafile/seafile-data/accounts.db`, `%USERPROFILE%/ccnet/accounts.db`, or `<data-drive>/Seafile/seafile-data/accounts.db`
- **Linux (`seaf-cli` & GUI client)**: `~/.ccnet/accounts.db`, `~/.seafile-data/accounts.db`, or `~/.config/seafile/accounts.db`
- **macOS**: `~/.seafile-data/accounts.db` or `~/Library/Application Support/Seafile/accounts.db`

No manual configuration or token entry is required!

### Method B: Configuration File (`~/.git-seafile.json`)
Ideal for headless servers, secondary machines, or CI runners:

**The easy way:** run `git-remote-seafile login`. It asks for the server, your username and password (and a two-factor code if the server wants one), gets a token from the server's own token endpoint and keeps it in git's credential store ([Method D](#method-d-gits-credential-store-no-token-in-a-file)), or in this file, with owner-only permissions, when git has no lasting store. `--store file` always writes this file: use that for a scheduled job. The password is read from the terminal, sent once and never stored; plain `http://` servers other than localhost are refused, since the password would travel readable. The file holds one account, so logging in to a second server replaces the first (with a note). By hand:
Create `~/.git-seafile.json` in your user home directory:
```json
{
  "server": "https://seafile.example.com",
  "token": "d82f8a19234857bf9e349204958671bc9842"
}
```

> **How to get an API Token**:
> In Seafile Web UI, go to **Settings** → **API Token**, or run:
> ```bash
> curl -d "username=user@example.com&password=yourpassword" https://seafile.example.com/api2/auth-token/
> ```

### Method C: Environment Variables
Useful for automated scripts and CI pipelines:
```bash
export SEAFILE_SERVER="https://seafile.example.com"
export SEAFILE_TOKEN="d82f8a19234857bf9e349204958671bc9842"
```

> **`SEAFILE_SERVER` alone** says which server an address without one means; the login for that server is then looked for in
> the other places. A login saved for another server is not used.
>
> **Scoping note**: `SEAFILE_TOKEN` is only used when `SEAFILE_SERVER` is also set, and only
> when it names the same server as the remote URL. A token set on its own is **ignored**, with a
> note on `stderr` explaining why — a URL can name any server, and a token sent to one it was never
> meant for is a credential leak. Always set both variables together. The same rule applies to
> `~/.git-seafile.json`: a `token` with no `server` beside it in the same file is not used.

### Method D: Git's Credential Store (no token in a file)
On a machine with no desktop client, `login` keeps the token in whatever store git already uses
(Windows Credential Manager, macOS keychain, libsecret), and writes it to `~/.git-seafile.json` only when
git has no store:

```bash
git-remote-seafile login https://seafile.example.com --user you@example.com
```

A scheduled job that runs without your desktop session may not be able to read that store: use
`--store file` there. `--store credential` fails instead of falling back to the file.

The token is saved under the name `seafile-token+you@example.com`, read back to prove it was kept, and
only then is any old `token` removed from `~/.git-seafile.json`, which keeps just the server, the
user name and `credential_store: git`. If git has no credential helper configured, `login` says so and
changes nothing. It is the last source consulted, except when that file says `credential_store: git`,
in which case git is asked before the desktop client's `accounts.db`. Nothing is ever prompted for: a
missing credential is the usual "no credentials" error. Two Seafile servers on one host under one
account name may share an entry in a helper that ignores paths (git's `store`); use different account
names or `SEAFILE_TOKEN` for that case. A token the server refuses with `401` is erased from the store.

### Verifying Authentication
Run the built-in diagnostic check:
```bash
git-remote-seafile doctor
```
Expected output:
```text
[ ok ] logged in to https://seafile.example.com as user@example.com
[ ok ] every setting is at its default
```

### First-Use Check (`doctor`)
Checks everything a first push depends on, in order, and stops at the first failure:
```bash
git-remote-seafile doctor seafile://code/myproject
```
It reports the login, **how the URL was interpreted** (server, library, path), the safety guards, a write-and-delete probe inside the repository path, and a walk of that path for **Seafile conflict copies** (in a repository not yet upgraded, a copy under `refs/` stops `upgrade`; the check lists them and fails until they are resolved, [RUNBOOK §4](RUNBOOK.md)). With no URL it checks only the login.

```bash
git-remote-seafile doctor seafile://code/myproject --create-library
git-remote-seafile doctor seafile://code/myproject --set-history 30
```
`--create-library` creates the library when it does not exist, unencrypted and with 30 days of history (without the flag, doctor on a terminal asks; a script gets a hint). `doctor` also reads the library's history setting and prints a `Warning:` when it keeps everything (removed packs then stay on the server) or nothing (no undo for a mistaken `gc`); `--set-history DAYS` changes it. See [8.0.1](#801-library-history-setting).

A push whose pack the server refuses (HTTP 413, or a connection closed mid-upload) removes what it uploaded, rebuilds with a cap half the size, and tries again, up to six times; after a 413 it keeps four fifths of the cap that worked as `remote.<name>.seafilegcmaxpackmib` in that repository's git config (beside the remote that refused; a push by URL has no remote name and keeps nothing) and prints a `Notice:`. A closed connection alone is retried the same way but not remembered, since it may have been the network. A proxy limit below 128 MiB also refuses the chunks of a file of 1 GiB or more, which then cannot be pushed; a single object larger than the limit but smaller than 1 GiB cannot be pushed either, and such a push fails before any ref is written until the server's limit (nginx's `client_max_body_size`) is raised.

### Output and Exit Codes
Every subcommand follows one convention, so scripts can rely on it:

| | |
|---|---|
| stdout | The command's result or report, including the verdict of a report command (`doctor`'s `[FAIL]`). |
| stderr | Usage errors, failures that prevented a result, and warnings. |
| exit `0` | Done, or nothing to do. |
| exit `1` | The command ran and the answer is "no", or it failed. |
| exit `2` | The command line was wrong (missing operand, unknown command). |

### Behavioural Configuration

| Git config key | Environment variable | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `seafile.gittimeout` | `SEAFILE_GIT_TIMEOUT` | `300` | Seconds one git subprocess may run before it is killed. Raise it when a multi-GB push, fetch or `gc` times out (system/global scope or environment only). |
| `seafile.gcthreshold` | — | `20` | Count of *small* packfiles at which a push suggests `gc`, and at which `gc` merges them. Large packs never count toward it. |
| `seafile.gcmaxpackmib` | — | `1024` | The largest pack the helper writes, in MiB (`pack-objects --max-pack-size`, for pushes and for `gc`): a bigger push arrives as several packs. `remote.<name>.seafilegcmaxpackmib` sets it for one remote and wins over this key; the helper writes that one itself after a refused upload. Packs at least half this size count as full and are left where they stand by `gc`. A single object larger than this still becomes one larger pack (uploaded in chunks); the cap bounds everything else, which keeps each upload and each merge short. One tested server accepted 1.75 GiB in a single request and reset 2 GiB. |
| `seafile.forcefilehost` | `SEAFILE_FORCE_FILE_HOST` | `false` | Force download/upload links onto your server's **host** (a wrong scheme on the same host is always corrected). |
| — | `SEAFILE_STRICT_REFS` | unset | Set to `1` by a caller that decides what to *delete* from what it fetches (the snapshot tool's `payload gc`): the listing then fails, instead of warning and leaving out a ref whose file cannot be read. Not a setting to put in your shell profile. |
| — | `SEAFILE_MAY_BE_THE_FIRST_PUSH` | unset | Set to `1` by the snapshot tool for the one question it asks before a first push: a folder with packfiles and no log then counts as a repository without branches, as it does for `git push`. Do not set it yourself: a clone would show an empty repository where a push was stopped. |

`git-remote-seafile doctor` lists the settings that are not at their default on your machine, with the value in force and where it comes from.

```bash
# Examples
git config seafile.gcthreshold 25
git config seafile.forcefilehost true

# The trusted-scope key is set globally, not per repository:
git config --global seafile.gittimeout 1800
```

> Values that would defeat the mechanism outright are refused with a stderr warning and the documented default is used instead: a `seafile.gcthreshold` below 1 (which would compact on every push), a `seafile.gcmaxpackmib` below 1 (which would make even the large consolidated packs movable), and a `seafile.gittimeout` that is not a positive number of seconds (which would kill every git command outright).
>
> **Retired keys.** `seafile.locktimeout`, `seafile.locklease`, `seafile.locksettle` (there is no lock since 0.12), `seafile.gcmaxmib` and `seafile.autogc` (a push merges nothing; plain `gc` merges) are no longer settings. A value still present in your git config is ignored.

**`seafile.gittimeout` is read from the trusted scope only** — the environment, or the system and global git config. A repository shipping it in its own `.git/config` is ignored, because a repository that could raise a safety ceiling is a repository that has taken away the protection it exists to provide. See [RUNBOOK.md](RUNBOOK.md) §8 for what the timeout bounds and when to raise it.

**`seafile.forcefilehost`** deserves a note. Seafile returns a short-lived URL for every file transfer, and there are three cases to tell apart:

- A **relative** link (a bare path rather than a full URL) is always completed against your server, regardless of this setting. That is not a rewrite — it is the only way the link can be used at all.
- A link naming **the same host and port as your server but over plain `http`**, while your server is `https`, is corrected to `https` automatically. This is a common reverse-proxy artefact and it cannot be left alone: an upload `POST` sent to the `http` URL is answered with a redirect, and a redirected `POST` is re-issued as a `GET`, which the upload endpoint rejects with `HTTP 400`. Downloads survive the same redirect, uploads do not — which is why only pushes break. The correction is one-way: `https` is never downgraded to `http`.
- A link naming a **different host** is left exactly as the server sent it. A **clustered or object-store-backed** deployment genuinely serves files from a different host, and forcing it onto the API host would make it 404. If instead you have a **reverse proxy** returning an internal host (`http://internal-docker-host:8082/...`) that your machine cannot reach, set this to `true` to rewrite the link's host onto your configured server.

The host comparison is exact, port included: `http://your-server:8082/...` is a different endpoint rather than a mistyped scheme, and is left alone.

### TLS, Private CAs and Proxies

The helper makes no TLS decisions of its own: there is deliberately no `verify` option and no flag to disable certificate checking. Trust and proxying come from the environment, through the standard variables the underlying HTTP library honours.

| Variable | Effect |
| :--- | :--- |
| `REQUESTS_CA_BUNDLE` | Path to a CA bundle — the usual answer for a **self-hosted instance with a private CA** |
| `SSL_CERT_FILE` | Path to a CA bundle, honoured as an alternative |
| `HTTPS_PROXY` / `HTTP_PROXY` | Proxy URL for outbound requests |
| `NO_PROXY` | Comma-separated hosts that bypass the proxy; **include your Seafile host** if it is internal (`localhost` always bypasses it) |

```bash
# A self-hosted server with an internal CA, reached through a proxy
export REQUESTS_CA_BUNDLE=/etc/ssl/certs/company-ca.pem
export HTTPS_PROXY=http://proxy.internal:3128
export NO_PROXY=seafile.internal.example.com
```

> [!IMPORTANT]
> **Git's `http.sslCAInfo` is not read.** The helper is a separate process from `git-http-fetch`, so a setup that works for a GitHub remote can still fail here with a certificate error. Point `REQUESTS_CA_BUNDLE` at your CA — there is no way to disable verification, by design.

[SECURITY.md](SECURITY.md) covers the full credential and transport policy.

---

## 7. URL Syntax

Remotes use the `seafile://` URL scheme:

| Format | Example | Notes |
| :--- | :--- | :--- |
| **Full URL** | `seafile://seafile.example.com/code/myproject` | Explicit server, library, and path |
| **HTTPS scheme** | `seafile://https://seafile.example.com/code/myproject` | Fully qualified URL |
| **Port** | `seafile://seafile.example.com:8080/code/myproject` | Server on a non-default port |
| **Short URL** | `seafile://code/myproject` | Uses server from default configured account |
| **IPv6** | `seafile://[2001:db8::1]:8443/code/myproject` | IPv6 literal in brackets; the port is optional (`:80` → http, other ports → https) |
| **No path** | `seafile://code` | Library with no path defaults to the `git-repo` subfolder — the same as `seafile://code/git-repo` |
| **Ambiguous name** | `seafile://https://seafile.example.com/my.lib/team/repo` | A library named like a hostname (`my.lib`, `files.local`): the explicit server is what makes it a library |

- **Library**: Name of the Seafile library (e.g. `code` or `Documents`) or the library UUID. **The library must exist on your Seafile server before pushing.** (Create it in the Seafile Web UI, or let `git-remote-seafile doctor <url> --create-library` create it, [section 6](#first-use-check-doctor).)
- **A library name that contains a dot**: in the bare form the first segment is read as a *server* only when it has the shape of a hostname — dot-separated labels ending in an alphabetic one. So `seafile://notes.v2/team/repo` and `seafile://proj.2026/team/repo` are libraries (a numeric final label is not something a hostname can have), while `seafile://my.lib/team/repo` is read as the server `my.lib`. When a name could read either way, say which with the explicit form: `seafile://https://my.lib/team/repo` reads `my.lib` as the **server**, and `seafile://https://seafile.example.com/my.lib/team/repo` reads it as the **library**.
- **Path**: Path inside the library where bare repository objects will reside. Omitting it is allowed and means `git-repo`, so `seafile://code` and `seafile://code/` are the same remote as `seafile://code/git-repo`. No `seafile://` URL reduces to the bare library root: a path that normalises away — `seafile://code/%2F`, `seafile://code//` — falls back to `git-repo`. The root refusal is a backstop for a destination that arrives empty by some other route, not something a URL can reach. A percent-encoded separator is decoded **before** the path is split, so `%2F` acts as a separator and a `..` hiding behind one is refused like any other.
- **Scheme and port**: When the host carries a port, the scheme follows it — `:80` means `http`, `:443` means `https`, and **any other port keeps its number and uses `https`**. So `seafile://seafile.example.com:8080/code/repo` talks to `https://seafile.example.com:8080`, and a plain-HTTP server on a non-standard port needs the explicit form: `seafile://http://seafile.example.com:8080/code/repo`. A port that is not a number is refused with `Invalid Seafile URL format`, naming the host it could not parse — in the explicit form, and in the bare form when a library and a path follow the host (with fewer segments the first one is read as a library name) (`seafile://https://seafile.example.com:abc/code/repo`). An IPv6 literal must be bracketed — `seafile://[::1]/code/repo` works (scheme inferred: https, or http on `:80`) — while an unbracketed colon-bearing host is refused, with the bracketed spelling named.

### 7.1 Seafile Behind a Reverse Proxy Under a Path

Some deployments serve Seafile at `https://corp.example.com/seafile/` rather than at the root. A
`seafile://` URL cannot say so: the segment after the host is the **library**, so
`seafile://corp.example.com/seafile/code/app` asks for a library named `seafile`. The path belongs
to the *server*, and the server is set in one of three places, in this order of precedence:

```bash
# 1. the environment (the usual choice)
export SEAFILE_SERVER="https://corp.example.com/seafile"
export SEAFILE_TOKEN="<your token>"
git remote add origin seafile://code/myproject
```

```json
// 2. ~/.git-seafile.json
{ "server": "https://corp.example.com/seafile", "token": "<your token>" }
```

3. **The Seafile desktop client's account.** If the client works against that server, its stored
   account URL already includes the path, and nothing needs typing: `git remote add origin
   seafile://code/myproject` finds it. A URL that names only the host
   (`seafile://https://corp.example.com/code/myproject`) also picks the path up from the account
   or from `SEAFILE_SERVER`, because both name the same host and port. Where your settings name
   an account (`username`, or one in the address), the client's login is used only when it is that
   account's: otherwise the command stops and names who is signed in there.

What the path changes, and what it does not:

- Every API call goes under it (`https://corp.example.com/seafile/api2/...`), and a *relative*
  transfer link from the server is completed under it. An absolute link is used as the server
  gave it, so the server's `FILE_SERVER_ROOT` / `SERVICE_URL` must be set to the prefixed form
  (`https://corp.example.com/seafile/seafhttp`).
- **The token is still scoped by host and port, not by path.** A token for
  `https://corp.example.com/seafile` is sent to that authority and nowhere else.
- `git-remote-seafile desktop-url` cannot spell the path either: for such a server it prints the
  short form (`seafile://<library id>/<path>`) and names the `SEAFILE_SERVER` value on `stderr`.
- `doctor` shows the server it resolved, path included, which is the first thing to check when a
  request returns 404.

**The no-code alternative: give the server a host name of its own.** If you control the proxy, or
can ask whoever does, terminate the path there, so that the helper never sees one:

```nginx
server {
    listen 443 ssl;
    server_name seafile-api.corp.example.com;
    location / {
        proxy_pass https://seafile-backend/seafile/;
    }
}
```

```bash
git remote add origin seafile://seafile-api.corp.example.com/code/myproject
```

This needs no setting and no special-casing anywhere, and it is the better choice when the
server is shared by many users, because nobody has to remember an environment variable. The
server's own `SERVICE_URL` and `FILE_SERVER_ROOT` must then name the new host.

---

## 8. Daily Workflows

### 8.0 Prerequisite: Create Your Remote Library on Seafile
Before pushing your first repository to Seafile:
1. Log into your Seafile Web UI (`https://seafile.example.com`).
2. Click **New Library** and choose any name you like (such as `code`, `git-repos`, or `projects`). We will use `code` in the examples below.
3. **Important**: Leave this library **unsynced** in your Seafile desktop client applet. Do not sync it to your local drive.
4. **Set the library's history to a few days** (see [8.0.1](#801-library-history-setting)); full history keeps every pack the tool later removes.

*Shortcut:* `git-remote-seafile doctor seafile://code/myproject --create-library` does steps 2 and 4 in one command (an unencrypted library with 30 days of history); step 3 stays yours. `doctor` also reports the history setting of a library that already exists, and `--set-history DAYS` changes it.
*(Alternatively, if storing within an existing synced library like `Documents`, store under an ignored subfolder such as `seafile-git/` and add it to `<library-root>/seafile-ignore.txt` before pushing, noting that `seafile-ignore.txt` only applies at the library root and cannot retroactively ignore already-synced folders).*

### 8.0.1 Library history setting

A Seafile library keeps a history of every change to its files, and has a setting for how long (Library settings -> **History Setting**: *Keep full history*, *Don't keep history*, or *Only keep a period of history* with a number of days). It decides how much disk a Git remote costs and what you can undo on the server. **Recommended for a library that holds remotes, snapshot vaults or payload objects: keep a period of history, 7 to 30 days.**

| Setting | What it means here | When to use it |
| :--- | :--- | :--- |
| **A period of history (7 to 30 days)** | A pack, ref or payload object that is deleted or overwritten can be restored from the web UI for that long, then its blocks are reclaimed. | The default choice, and the right one for a vault you cannot recreate. |
| **Don't keep history** | Nothing can be recovered on the server. Deleted blocks are reclaimed at the next server GC. | Scratch and test libraries, or a remote that is a pure mirror of a repository you still have elsewhere. |
| **Keep full history** | Every deleted pack, merged-away pack and removed payload object stays on the server's disk forever. | Avoid for remotes: the history view is also noisy, because each push is about 5 entries (pack, index, log entry and what the library records around them). |

Why not full history: Git already records the history of what you store, so the library's own history only duplicates it. What it *does* keep is everything the tool later removes. `gc` deletes the packs it merged; `payload gc --payload-delete` deletes unreferenced objects; a snapshot vault that rewrites history leaves old packs behind. With full history none of that space comes back, however many times you compact.

Why not no history, for data you care about: the server's history is the only undo for an operation that went wrong *outside* Git: a `--payload-delete` run against the wrong remote, a client that ignored the log and overwrote a file, or a web-UI delete by mistake. (Restoring an earlier state is safe: clones notice it, see section 12). Seven days costs little and covers a weekend and a slow reaction.

Things to know:

- **The setting is per library, and changing it is not retroactive on disk.** Space is reclaimed when the history it protected has expired *and* the server's garbage collection (`seaf-gc`) has run, which is an administrator task. Deleting data frees the library's *quota* at once; the disk follows later.
- **It does not replace backups.** It is a safety net for days, not a retention policy. Payload retention (`payload gc`, `--payload-keep`) is separate and works at the application level.
- **A server administrator may restrict the choices**, or set a default for new libraries. Check an existing library before first use; a library created long ago may be on full history.
- **Encrypted libraries** are refused by the tool whatever their history setting.

### 8.1 Push an Existing Project to Seafile
```bash
cd C:/code/myproject

# Add the Seafile remote
git remote add origin seafile://code/myproject

# Push and set upstream tracking
git push -u origin main
```

### 8.2 Clone on Another Machine
On your laptop or secondary computer (with `git-remote-seafile` installed):
```bash
git clone seafile://seafile.example.com/code/myproject
```

> [!NOTE]
> **A `--depth` or `--filter` clone is a full clone.** The helper does not implement Git's `depth` or `filter` options. Git sends them anyway, the helper answers `unsupported`, and Git then falls back to a full clone, after the helper says in a `Note:` that the option is ignored — so `git clone --depth 1 seafile://…` and `git clone --filter=blob:none seafile://…` cost exactly what a plain clone costs. Nothing is broken; nothing is smaller either. What the helper does handle is a repository that is shallow or partial for some *other* reason (cloned from a different remote, restored from a bundle): the fetch-skip optimisation reasons from tip-commit presence, which implies a complete object store only in a full clone, so the helper withholds the skip there and fetches the pack instead of leaving `git checkout` to report missing objects.

> [!NOTE]
> **Symlinks survive the repository, but not every Windows checkout.** A symlink is an ordinary tree entry — mode `120000`, with the link target stored as the blob's content — so packfiles carry it verbatim and a clone on Linux or macOS reproduces real links. Windows is the exception: unless `core.symlinks` is enabled (Developer Mode, or an elevated process), Git checks a link out as a **regular text file whose contents are the target path**. The repository is unaffected and `git status` stays clean, because Git knows the entry is a link; only that working tree differs, and a clone on a symlink-capable machine gets the links back (`git seafile-snapshot restore` reports such links in a `Warning:` and goes on; see SNAPSHOT_GUIDE.md). Nothing in the helper needs to special-case this — there is no symlink code in it, because a packfile never had a link to preserve.

### 8.3 Normal Fetch, Pull, and Push
All standard Git commands work transparently:
```bash
git pull origin main
git push origin feature-branch
git push origin :old-branch   # Deletes remote branch
```

`--dry-run` works too, and it is genuinely read-only: the helper reports which
refs would move without building a packfile, or writing
a single ref.

```bash
git push --dry-run origin main
# To seafile://code/myproject
#    a1b2c3d..d4e5f6a  main -> main
```

### 8.4 Set or Change Remote Default Branch (`set-head`)
If you want to designate or change the default branch checked out on clone (e.g. from `master` to `main`, or to `dev`):
```bash
git-remote-seafile set-head seafile://code/myproject main
# Updated remote HEAD on seafile://code/myproject to refs/heads/main (was refs/heads/master)
```
The command verifies the branch exists on the remote first, and the output names the HEAD value it replaced — an aid when recovering a remote that points at the wrong default branch.

### 8.5 Dual-Remote Setup (GitHub + Seafile)
You can maintain your primary open-source or team remote on GitHub while maintaining a private mirror on Seafile:

```bash
# Add both remotes
git remote add github git@github.com:username/myproject.git
git remote add seafile seafile://code/myproject

# Push to either
git push github main
git push seafile main
```

Or configure `origin` to push to both targets with one command:
```bash
git remote set-url --add --push origin git@github.com:username/myproject.git
git remote set-url --add --push origin seafile://code/myproject

# Now this updates both destinations:
git push origin main
```

> [!WARNING]
> **If you also use Git LFS, a remote with two addresses splits your objects.** Git LFS has one destination for a remote, so the large files go to Seafile only and GitHub gets LFS pointers with no objects behind them. Give each address a remote of its own and run `git-remote-seafile lfs-setup`: GitHub then keeps its own large files (§11.1). **Two `seafile://` remotes do not:** a repository has one Seafile place for large files, so a push to the second remote leaves its large files at the first (`lfs-setup` and `doctor` name it). Do not delete the first; for a full second copy, push from a second clone that is set up for the second remote.

---

## 9. Concurrency & Conflict Prevention

`git-remote-seafile` enforces standard **fast-forward safety**:

1. If User B pushes changes to `main` while User A is working:
2. User A attempts `git push origin main`.
3. `git-remote-seafile` verifies the remote ref. Seeing that the remote branch has advanced, it rejects the push:
   ```text
   To seafile://code/myproject
    ! [rejected]        main -> main (non-fast-forward)
   error: failed to push some refs
   ```
4. User A simply pulls and merges/rebases:
   ```bash
   git pull --rebase origin main
   git push origin main
   ```
5. **No conflict copies** (`SFConflict`). Every conflict file in the failures
   described in §4 is produced by the Seafile *sync daemon*, and the guardrails
   in §2.4 keep this tool's own writes out of a synced folder. With the library
   that holds the remote left unsynced — the arrangement §2 asks for — nothing
   touches those files but Git.

   > [!NOTE]
   > That is a claim about the paths this tool writes, not about the Seafile
   > *server*. The server itself does **not** protect you: measured against a
   > real Seafile CE 13.0.28, twelve simultaneous `replace=1` uploads of one path
   > all returned success and left the path plus six
   > `<name> (SFConflict <user> <date>)` copies beside it. That is why the design
   > avoids the situation (every change is a write-once log entry that counts
   > only when it reads back as the writer's own bytes — `DESIGN_0.12`, and a
   > check of the directory for conflict copies), and why a bypassed rule shows up
   > as a warning naming the copy rather than as a silent loss.

---

## 10. Cleaning Up (`git-remote-seafile gc`)

Each `git push` uploads one small pack. Over time (50+ pushes) a clone downloads dozens of them. `gc` keeps the repository tidy; a push never deletes anything.

### 10.1 What `gc` Does

```bash
git-remote-seafile gc seafile://code/myproject
git-remote-seafile gc seafile://code/myproject --full
```

- **Plain `gc`** forgets what is old enough, sweeps uploads that no push ever named, and merges small packs once there are `seafile.gcthreshold` (default 20) of them. Nothing a branch or tag reaches is ever removed.
- **Every delete takes two steps.** The log first gets an entry that no longer names the file, and that entry is read back as yours. Only then is the file deleted. A delete that is late or sent twice costs nothing, because no entry names the file and no name is used twice. If the log cannot be read and hash-checked, nothing is deleted in that run.
- **How long things are kept.** A pack that a merge replaced: 1 day. A file `upgrade` set aside, and a large file `payload gc --payload-delete` took out of use: 30 days. Uploads that no entry names: 90 days. The temporary of a killed large-file upload: 7 days. A pack that failed its check is never deleted by `gc`; `repair` and you decide.
- **`--full`** does not merge small packs. It moves the objects that no branch or tag reaches (rolled-back work) into a pack that is kept for a month and then deleted; what is still reachable stays where it is. The refs it protects are all in the log, so a folder permission cannot hide one (this is why `upgrade`, which writes them there, must be run by an account that sees every folder); what a permission can do on Seafile Professional is make a read fail, and `gc --full` stops on any pack it cannot read whole and checked against the log's hash (it never decides from a shorter listing). Run it as the library's owner all the same: the owner is the one account that sees every folder.
- **Scratch space.** Merging downloads the small packs into the temporary directory and writes the merged pack beside them: about twice their size must be free there. `gc` checks first and stops before downloading when it is not. Point `TMPDIR` (Linux/macOS) or `TEMP`/`TMP` (Windows) at a volume with room.
- **Exit codes.** `0` on success and on "nothing to do"; `1` when something failed, so a scheduled job can gate on it.
- **Large files kept by the snapshot tool** are cleaned by `git seafile-snapshot payload gc` (section 15), which keeps its own two-step design.

### 10.2 The Tip After a Push
After a push the helper counts the small packs (below half of `seafile.gcmaxpackmib`, default 1 GiB). From `seafile.gcthreshold` (default 20) it prints:

```text
Notice: Remote repository has 22 small packfiles (threshold: 20), totaling 0.1 GiB.
Tip: Run 'git-remote-seafile gc seafile://...' to merge them.
```

Before 0.12 the helper merged inside the push (`seafile.autogc`). That setting is gone.


### 10.3 Multiple Commits, Rollbacks, Branching & Performance Impact

Understanding how `git-remote-seafile` handles complex Git workflows and remote compaction:

#### 1. Batch Commits (Pushing 1 vs. 100 Commits)
- **$O(1)$ Network Overhead**: Whether you push 1 commit or 100 commits at once, Git discovers all reachable new objects and bundles them into **a single `.pack` and `.idx` pair**.
- **Bandwidth Efficiency**: Git applies delta compression across commits locally before upload, minimizing upload size.
- **Latency**: the upload is a fixed 1–2 files regardless of commit batch size, so push time does not grow with the number of commits.

#### 2. Rollbacks & Force Pushes (`git reset --hard`, `git push --force`)
- **Fast & Safe**: A force-push (`+refs/heads/main`) updates the remote branch ref to the older commit SHA without uploading any unnecessary packfiles.
- **Only what you saw**: as with any git server, a forced push or a delete replaces only the value git listed when the push began. If somebody pushed to that branch or tag in between, it is refused ("the branch moved since it was listed") and their commit stays; fetch, look at it, and push again. `--force-with-lease` also covers the time since your last fetch.
- **Storage Lifecycle & Pruning**: The rolled-back commits remain in existing packfiles as *unreachable (dangling) objects*. Plain `gc` keeps them. `gc --full` moves the packs that no branch or tag reaches aside and deletes them a month later (a month in which a restored branch would still find them). Raw block storage on the Seafile server is reclaimed only when its administrator runs `seaf-gc` after the library's history retention window.

#### 3. Branching & Multi-Branch Management
- **Branch Independence**: Every ref is a name in the log's newest entry. Pushing a new branch only uploads objects unique to that branch (base commits on `main` are not re-uploaded).
- **Global Cross-Delta Compression**: When compaction runs, `gc` reads **all** branches and tags from the log. Objects across all branches are packed together, optimizing deduplication and significantly reducing storage for long-lived feature branches.

#### 4. Measured Cost

Seafile CE 13.0.28, one server, small commits; your network will differ.

| What | Measured |
| :--- | :--- |
| An ordinary push | about 1 s on the test server (before 0.12: 2.3 s, most of it the lock) |
| Library history entries per push | about 5 (pack, index, log entry, and the read-back) — each push is a burst of small commits in the library's history |
| A merge of 20 small packs | about 4 s, and about 65 history entries (20 packs and their indexes deleted) |
| A 4 GiB merge (9 packs → 4) | 3 min 43 s measured with the old lock held throughout: ~64 s download, ~30 s repack, ~2 min upload; peak scratch 8 GiB (2× the data), peak memory ~4 GiB while git maps the packs. Pushes made meanwhile are not blocked since 0.12 |
| Largest single request accepted | 1.75 GiB; a 2 GiB request was reset — hence the pack size cap, and chunked upload (`Content-Range`) for anything over 1 GiB: 2.5 GiB and 5 GiB files were assembled, downloaded and compared byte-identical |


---

## 11. Git LFS (Large File Storage) Integration

A push that stores a file over 100 MiB in git itself (not through LFS) says so and goes on.

`git-remote-seafile` implements the official **Git LFS Custom Transfer Agent** protocol. You can store multi-gigabyte models, datasets, or video assets in Seafile while keeping Git repository history fast and light.

**Keep an independently verified copy.** An upload can reuse an object with the expected name and size without reading it back. A damaged object of the same size can therefore survive a successful push. Downloads check the content hash. For a recovery check, fetch the affected objects into a separate empty LFS cache and compare the bytes with the expected object IDs. If they differ, preserve the good local copy and the damaged store. Recover from verified backup data or use a separate destination. Repeating the push may skip the same object again.

### 11.1 Configure Git LFS in Your Repository
**The easy way:** in the repository, run `git-remote-seafile lfs-setup`. It reads the library from the repository's `seafile://` remote (or from a URL you pass), writes the settings below, and is safe to run again, which is also how you repoint LFS after the remote moves. An agent `path` you set by hand is kept, with what its `args` hold before `lfs-transfer`. If the repository has other remotes it selects the agent for the `seafile://` ones only (see the warning below); `git config lfs.standalonetransferagent seafile` sends the large files of every remote to Seafile, if you mean that. It also warns when `git-remote-seafile` is not on `PATH` or Git LFS is not installed, and `doctor`, run inside the repository, warns when the LFS settings still name a library the repository's remote no longer does.

By hand, in your local repository:
```bash
# 1. Enable custom transfer agent
git config lfs.customtransfer.seafile.path git-remote-seafile
git config lfs.customtransfer.seafile.args "lfs-transfer seafile://code/myproject"
#    git-lfs hands the value to a shell: write a space as %20, and signs such as
#    $ & ( ) ' as %24 %26 %28 %29 %27 (seafile://My%20Library/proj).
#    lfs-setup does this for you.
git config lfs.customtransfer.seafile.direction both
git config lfs.standalonetransferagent seafile
#    a label for Git LFS (see below); without it Git LFS first tries "ssh seafile"
git config remote.origin.lfsurl https://seafile.invalid

# 2. Track large files
git lfs track "*.bin" "*.weights" "*.mp4"
git add .gitattributes
git commit -m "chore: configure Git LFS for Seafile"
```

> [!WARNING]
> **`lfs.standalonetransferagent` applies to *every* remote, and the destination library is a second setting.** That one line tells Git LFS to use `seafile://code/myproject` for all LFS transfers in this repository, regardless of which Git remote you are pushing to. In a dual-remote setup (§8.5), `git push github main` sends the commits to GitHub and the **large files to Seafile** — so the GitHub side holds LFS pointers whose objects it does not have, and a clone from GitHub cannot resolve them.
>
> If this repository has more than one remote, run `git-remote-seafile lfs-setup`: it selects the agent for the `seafile://` remotes only, and the others keep their own LFS. By hand, for a remote named `origin` (instead of `lfs.standalonetransferagent`, so unset that one):
> ```bash
> git config remote.origin.lfsurl https://seafile.invalid
> git config lfs.https://seafile.invalid.standalonetransferagent seafile
> ```
> Git LFS selects an agent for one remote by that remote's **LFS address**, and a `seafile://` remote has none, so the first line gives it one. It is a label: nothing is ever sent to it (`.invalid` never resolves), and your Seafile server's own address there does not work. An `lfs.url` (also in `.lfsconfig`) wins over it for every remote; `lfs-setup` warns about one. Leave the `lfs.customtransfer.seafile.*` settings in place: they define the agent this key selects.
>
> If you point a remote at another kind of server later (`git remote set-url origin <GitHub address>`), run `git-remote-seafile lfs-setup` again: until then the large files of that remote still go to Seafile. `doctor` names such a remote.
>
> Two things the snippet above does not say. First, `lfs.customtransfer.seafile.args` names the destination library a **second** time, so changing the push remote does not update it; a stale library name there surfaces only when a large file is actually transferred. Second, `lfs.customtransfer.seafile.concurrent` defaults to `true`, so Git LFS runs several agent processes at once — safe here, because each process gets its own scratch directory and transfers a disjoint set of objects, and the LFS path takes no repository lock.

**`git lfs prune --verify-remote` verifies nothing here.** Git LFS says "verified with remote" of every file without asking this program, and `doctor` does not look at large files either. Before a prune run `git lfs push --all <remote>`: it asks the server for every one of them by name and size and uploads what is missing.

Run `git lfs install` once on each machine first. Without it `git lfs track` reports success and the files go into git whole.

**A second machine.** A plain clone cannot fetch the large files, because the settings above live in the repository that was cloned, not in the clone. Clone without them, then set up and fetch:
```bash
GIT_LFS_SKIP_SMUDGE=1 git clone seafile://code/myproject
cd myproject
git-remote-seafile lfs-setup
git lfs pull
```
In PowerShell, set `$env:GIT_LFS_SKIP_SMUDGE = "1"` before the clone and remove it afterwards. After a clone that failed with `Clone succeeded, but checkout failed`, run `git-remote-seafile lfs-setup` in it and then `git restore --source=HEAD :/`.

### 11.2 Push and Pull Normally
```bash
git add large_model.bin
git commit -m "feat: add model weights"
git push origin main
```
- Git pushes small commit pointers through `git-remote-seafile`.
- Git LFS invokes `git-remote-seafile lfs-transfer` to stream large binaries directly into the Seafile repository's `/lfs/` storage.
- An object is reported uploaded only once the server lists it at its size; an upload the server (or a proxy) acknowledged but did not store fails with `the server accepted the upload but does not list ...`, and pushing again uploads it.

### 11.3 Memory Behaviour on Large Transfers

Transfers are **streamed**, not buffered in RAM:

- **Upload** streams the file in chunks with calculated `Content-Length` via `StreamingMultipartFile` (pure-Python streaming generator), avoiding monolithic multipart RAM buffering. Packfiles generated during `push` are staged directly onto disk inside `.git` scratch storage rather than buffered in RAM, and are cleaned up immediately following transfer.
- **Download** streams responses directly to temporary disk files in chunks (both for LFS objects and Git packfiles during fetch/clone).
- **Smart Pack Fetch Filtering**: During `fetch`, the helper inspects requested commit objects against local availability. If all requested commits already exist locally, remote pack downloads are bypassed entirely.

A multi-gigabyte repository transfer or model therefore does not need multi-gigabytes of RAM.

> [!NOTE]
> Transfers emit standard Git LFS `progress` events during sustained transfers, allowing Git LFS to render incremental progress counters during large uploads and downloads.

---

## 12. Several Users at Once

For teams, or CI runners that push at the same time, there is no lock and nothing to clear. Every change to the repository (a push, a `set-head`, a `gc`) is one write-once entry in the repository's log, `log/<number>`. The entry is a file whose name is the next number; **it counts only if reading it back returns your own bytes.** Two clients that write the same number at once both look, and only one is the writer; the other is told its push was not accepted and runs `git pull` or pushes again.

- **A crashed push leaves nothing to wait for.** Its uploads are named by no entry, so they are not part of the repository; `gc` sweeps them later.
- **A slow push does not block another one.** They may take turns, but nobody holds anything.
- **A stale clone is told so.** `git push` of a branch that moved is refused with `fetch first` or `non-fast-forward`, as with any remote. `--force-with-lease` works, and says `stale info` when the branch is not where you last saw it.
- **Several accounts** on one library work the same way. A reader with read-only access can clone and fetch; a push needs write permission.
- **The log never goes back unseen.** Each clone remembers the newest entry it has seen (`.git/seafile-log-seen.json`). If the repository is later at an earlier entry (a folder restored from a backup or from the library's history), the clone refuses with "put back to an earlier state". If that was on purpose: `git-remote-seafile doctor <url> --accept-rollback`.

- **An unreadable final entry stops publication.** Clone and fetch also stop. Outside a Git repository, a diagnostic listing may show an earlier, incomplete state with a warning. Use [RUNBOOK §2](RUNBOOK.md) before any recovery or rollback decision.
- **Old versions cannot write by mistake.** `upgrade` leaves a marker that makes versions 0.3 to 0.11 fail on the repository instead of writing into it.


### The server's request limit

Seafile limits an account to 3,000 requests a minute, shared by all its machines. A push makes 100 to 250 of them. Past the limit the server answers 429 and the tool waits and tries again, so a big job or several machines at once go slower but do not fail. You do not need to change anything for a small team. If first uploads or busy hours keep waiting on your own server, an administrator can raise the rates in seahub's `REST_FRAMEWORK` throttle settings (`DEFAULT_THROTTLE_RATES`, in `seahub_settings.py`), then restart seahub.

`git-remote-seafile doctor <url>` also says which versions on which machines wrote to a repository lately.

---

## 13. Desktop Integration & Path Helper

If you have a local folder synced via the Seafile desktop client, you can convert its filesystem path to the exact `seafile://` remote URL:

```bash
git-remote-seafile desktop-url "C:\path\to\synced-library\myproject"
# Output: seafile://seafile.example.com/code/myproject
```

An official Qt desktop client patch is also provided in `contrib/seafile-client-context-menu.patch` to add *"Copy Git Remote URL"* directly into the Seafile desktop applet's right-click menu.

---

## 14. Troubleshooting & Diagnostics

### Test Remote Connection
Check that the remote can be read and written, without cloning:
```bash
git-remote-seafile doctor seafile://code/myproject
```

### Deeper Recovery

The table below covers the common failures. For a repository that is unreadable, a repository put back to an earlier state, half-uploaded packfiles, or conflict artifacts inside `refs/`, see [RUNBOOK.md](RUNBOOK.md) — it gives the diagnosis and the recovery step for each, and lists what to capture before opening an issue.

### Is It Still Working?

At a terminal, a command that waits for the server or for git and has printed nothing for 5 seconds says so, again after 15, 30 and 60 seconds, and then once a minute:

- `Note: still working: 37 requests to the server so far.`: a slow link or a busy server. Let it run.
- `Note: still working: one request to the server has taken 30 s so far.`: a large upload, a slow answer, or no answer. A read is tried four times, 30 seconds each, so a server that is down or unreachable ends in an `Error:` after about two minutes. Ctrl-C is safe: run the same command again later.
- `Note: still working: sending to the server, 12.0 of 64.0 MiB so far.` (or `receiving from the server`): a transfer.
- `Note: still working: 3 of 40 file(s) by 4 parallel upload(s), 512.0 MiB so far; ...`: many files at once (`hasher(s)`: files being read on this machine).
- `Note: still working: git has been running for 20 s.`: git reads or packs on this machine, or waits for a push or fetch of its own.

Nothing of this is printed into a pipe or a log file, or by `git push -q`. Some Windows terminals (older Git Bash windows) look like a pipe to a program and show none of it either.

### Common Issues

| Error | Cause | Resolution |
| :--- | :--- | :--- |
| `fatal: remote helper 'seafile' not found` | Helper binary not in `PATH` | Ensure `git-remote-seafile` or `git-remote-seafile.bat` is in a folder listed in your system `PATH`. |
| `DANGEROUS PATH COLLISION DETECTED (Trap 1)` | Local working tree is inside synced library at identical remote path | Change remote to an unsynced library (`seafile://code/repo`) or use an ignored subfolder (e.g. `seafile://Documents/seafile-git/repo`). |
| `UNIGNORED REMOTE PATH IN SYNCED LIBRARY (Trap 2)` | Remote destination in synced library is not in `seafile-ignore.txt` | Add the target subfolder (e.g. `seafile-git/`) to `seafile-ignore.txt` at the synced library root. |
| `Seafile library not found: 'XYZ'` | Library not yet created, name typo, or permissions | Create the library in the Seafile Web UI or with `git-remote-seafile doctor <url> --create-library`, or fix the spelling. The helper suggests close matches, and does not retry this error. |
| `Note: ... there is no folder '...' in library '...'. Either nothing has been pushed to this address yet ..., or the address is mistyped` (clone, fetch, `ls-remote`, `doctor`) | There is no repository at the address. A new repository and a mistyped address look the same, so git ends as for an empty repository (a clone exits 0) | For a new repository, push. Otherwise correct the URL: `git remote set-url origin seafile://<library>/<path>`, or clone again. If the repository's folder was deleted by mistake, restore it from the library's trash **before** anyone pushes to the address: the trash does not list a folder once one of that name exists again |
| `git clone` of a repository with a 4 GiB+ file never finishes (Windows) | Git for Windows with `core.autocrlf=true` (its default) cannot check out a blob of 4 GiB or more: measured, a 5 GiB blob stalled a clone for 240 s+, and `git add` of such a file silently *truncates* it (5 GiB became 1 GiB) | `git clone -c core.autocrlf=false <url>`; for files this large set `core.autocrlf=false` *before* `git add`, or use the snapshot tool, which always stages byte-exact. The helper prints a warning when it sees such a pack. |
| `HTTP 401 Unauthorized` | Invalid or expired token | Run `git-remote-seafile login` to sign in again (or `git-remote-seafile doctor` to see which credentials are in use). |
| `Could not find Seafile credentials for '…'` | `SEAFILE_TOKEN` was set without `SEAFILE_SERVER`, so it was ignored | Set `SEAFILE_SERVER` alongside the token. A token is only sent to the server it names — see [SECURITY.md](SECURITY.md). |
| `Warning: the server refused an upload of … (HTTP 413)` (or `the connection was closed`) | A reverse proxy's request-size limit (nginx `client_max_body_size`) is smaller than the pack | Nothing to do: the push removes what it uploaded, rebuilds in smaller packs and goes on, up to six times. After a 413 it keeps four fifths of the size that worked as `remote.<name>.seafilegcmaxpackmib` in that repository and says so in a `Notice:`. If the push gives up, the limit is below 4 MiB and the proxy needs raising ([RUNBOOK.md](RUNBOOK.md) section 6). |
| `login`: `Error: http://… is plain HTTP` | `login` will not send a password unencrypted | Use the server's `https://` address. |
| `HTTP 403 Forbidden` on push | Read-only library permissions | Ensure your Seafile account has Read-Write permission on the target library. |
| `Failed to get download link for ...: HTTP 403` (or `HTTP 500` with an HTML page) on the **first** push to a new path | Seafile Professional answers a file read under a folder that does not exist with 403 (one level missing) or a 500 page (two or more); Community Edition answers 404 (issue 6, measured on Pro 13.0.29). Later versions ask for the folder's listing and treat a missing folder as "not there yet". A 403 that remains means the account may not read that folder. | Upgrade. If the message still appears, check the library's and the folder's permissions, then run `git-remote-seafile doctor <url>` and add its output to the issue. |
| `error <ref> stale info` | `git push --force-with-lease` and the remote moved since you last fetched | `git fetch`, look at what landed, and push again. |
| `... has seen entry N: it has been put back to an earlier state` (or `... and written on again, or the log was replaced`) on a fetch, pull or push | The repository's folder was restored from a backup or from the library's history, moved, replaced, or deleted in the web UI; the clone remembers the newest entry it has seen (`.git/seafile-log-seen.json`) and will not take an older state silently | If it was deleted by mistake: restore the folder from the library's trash. If it moved: `git remote set-url <name> <new url>`. If it was restored on purpose: `git-remote-seafile doctor <url> --accept-rollback` in the folder the message names (for a snapshot, the vault's folder), then fetch. Nothing was fetched and no branch was pruned. |
| `Warning: the ref <name> is listed but its content could not be read ...` | (A repository not yet upgraded.) A ref file the server lists could not be downloaded (a transient failure, or a damaged file) | Re-run. A branch that is missing from `git ls-remote` for this reason is *not* gone; do not run `gc` until it reads. `gc` refuses in this state. |
| `answered with Content-Encoding` (a download is refused) | A file host or proxy compressed a pack or object download; its length is then wrong | The client asks for `identity`; fix the proxy so it does not compress `/seafhttp/` responses. |
| `--x does not apply to --mode` (exit 2; a `Warning:` up to 0.10.x) | The mode never reads that option; it was always ignored | Drop the option; the run is the same without it. See "Options by mode" in `SNAPSHOT.md` |
| `restore destination is not a directory` (a restore stops) | `--into` names an existing file | Give a new or empty directory |
| `cannot expand ~name` / `has no parent to put a vault beside` (the snapshot tool stops) | A path with `~user` for a user the machine does not know, or a source that is a drive root with no `--vault` | Spell the path out; pass `--vault <directory>` |
| `push complete (the remote already has this snapshot)` | The push landed and only its answer was lost; the tool found its own commit on the remote and did not push again | Nothing: the snapshot is stored once |
| `payload gc --payload-delete` refuses: `... snapshots under a hidden folder would look unreferenced` | Seafile Professional, and the account is not the library's owner: a folder permission could hide snapshots from it, and retention would delete what only those reach | Run it as the library's owner. A report, plain `gc` and `gc --full` are not affected. |
| `... this library is owned by a group (...), so no account is its owner ...` | A Seafile Professional group (department) library: there is no owner account to run it as | `payload gc --payload-delete` refuses to run on it. Keep what needs it in a library an account owns. Plain `gc` works, but an account that is not the owner deletes no folder (it says so and leaves the old copy of the refs for the owner's next `gc`: a folder delete removes what the account cannot see, measured on Pro 13.0.29). |
| `... the server did not say which edition it runs ...` | `/api2/server-info/` failed or gave no feature list (a proxy rule, an outage), so the tool cannot tell Community Edition from Professional | Retry; if it persists, fix the proxy so that the request gets through. |
| `Note: ... This report may count live objects as unused` (from `payload gc` without `--payload-delete`) | The account is not the library's owner on Seafile Professional, so a folder permission may hide refs, and objects only those refs reach are printed as unused | Read the number as an upper bound; delete nothing from it, and run `payload gc` as the owner for a count to rely on. |
| `lfs-transfer`: `the server accepted the upload but does not list <oid> ...` | The server or a proxy answered success for an LFS upload it did not store whole | Push again; if it repeats, check the proxy's request-size limit and the library's quota. |
| `Warning: <path> (1) appeared beside <path> as it was created ... it is left for you to delete in the web UI` | Two clients created the same folder at once (two first pushes to one new path); Seafile then makes a numbered copy. The helper removes such a copy only of its own folders (`.git-lock.d`, `refs`, `pack` ...), not of a folder you named | Nothing uses the copy. Delete it in the web UI when it is empty; the repository is the folder without the number. |
| `gc` says `a retired list could not be read, so nothing was forgotten or swept in this run: ...` | `gc` could not prove what may be deleted, so it deleted nothing | Do what the end of the message says: upgrade, run `repair`, or run `gc` again. |
| `fatal: bad object <sha>` on clone or checkout | A ref names objects no remote packfile carries — a pack was removed out of band, or an upload was interrupted after the ref landed | From a clone that holds the objects (`git fsck --full` proves it): `git-remote-seafile repair <url> --dry-run` names the broken refs, and re-running without `--dry-run` uploads what they need. It never deletes and never rewrites a ref; `repair` downloads every remote pack first and refuses, naming what it needs, when the temporary directory cannot hold about twice them (point `TMPDIR`, or `TEMP` on Windows, at a larger volume). |
| `the server returned a transfer link with an unreadable host` | A download or upload link had a backslash, userinfo or control character in its host | The helper will not send anything to it. Check the server's `SERVICE_URL` / `FILE_SERVER_ROOT` settings. |
| `N path(s) could not be read, so what they are, or hold, is not in the snapshot` | The snapshot tool met a file or folder it cannot open (a permission, an ACL) | Make it readable, or `--exclude` it on purpose. |

### Known Limitations and What They Mean for You

These are the places where the tool, Git, or Seafile stops short. None is hidden: each is either reported at run time or listed here with what to do. "Measured" means observed on a real server (Seafile CE 13.0.28 or 13.0.29, and Pro 13.0.29 where a row says so) rather than inferred; see [DESIGN.md](DESIGN.md) §4.3.1 for the evidence.

#### Concurrency and consistency

| Limitation | What it means for you | What to do |
| :--- | :--- | :--- |
| **Nothing is enforced by the server.** Seafile has no atomic compare-and-swap, so exclusion rests on the log: a change counts only when it reads back as your own bytes. | Helpers of this version never collide. A writer that ignores the log (an old version, a script, the web UI) can still overwrite a file. Old versions are fenced out by `upgrade`. Measured: simultaneous same-path uploads all report success and leave `(SFConflict …)` copies beside the file. | The helper reads every change back and warns about copies; do not edit the repository's folder by hand. |
| **A push of several refs is not all-or-nothing unless you ask.** One push is one log entry, but a ref that is refused (it moved, or would sit inside another) does not stop the others. | A push of several branches can land some and fail others; each ref is reported separately, exactly as git expects. | Use `git push --atomic` to make one refused ref stop all of them (every ref is then answered with an error and nothing is written), or re-run the push; completed refs are no-ops. |
| **A lost race is reported, not retried.** If another client moved the branch between the check and the write, you get `fetch first`. | Your push did not land; nothing is corrupted. | `git fetch`, integrate, push again. |
| **Each push is a burst of library commits.** Measured: about 5 history entries per push (pack, index, log entry and the read-back). | The library's history view is noisy, and server history grows with every push. | Use a library dedicated to remotes, not your document library. |

#### Size and storage

| Limitation | What it means for you | What to do |
| :--- | :--- | :--- |
| **A single request has a ceiling on some servers.** Measured on the test server: 1.75 GiB accepted, 2 GiB reset. | An uncapped 4 GiB merged pack failed at the upload. | Handled: every pack is capped at `seafile.gcmaxpackmib` (1 GiB), and files of 1 GiB or more upload in `Content-Range` chunks (5 GiB verified byte-identical). If your proxy is stricter, lower `seafile.gcmaxpackmib`. |
| **LFS objects are never reclaimed.** No command compacts or expires `/lfs/`, and an object whose name and size match is not uploaded again. | A repository that churns large LFS files grows `/lfs/` for good; a damaged object of the right size is accepted until a checkout fails its hash. | Delete unreferenced objects by hand in the web UI; `git lfs fsck` after a clone. |
| **`transfer.fsckObjects` and `fetch.fsckObjects` are not applied** to what the helper downloads: git does not pass them to a remote helper. Each pack is checked against the hash the repository log records, not object by object. | A malformed object a writer of the repository pushed is accepted by a fetch. | `git fsck` after fetching from a writer you do not trust. |
| **One object cannot be split.** A single blob larger than the cap becomes one larger pack. | It uploads in chunks and works, but it is not subject to the cap and a merge never moves it. | Nothing; it is frozen where it stands. |
| **Git for Windows cannot handle a 4 GiB+ blob with `core.autocrlf=true`** (its default). Measured: `git add` silently truncated a 5 GiB file to 1 GiB, and `git clone` of a real 5 GiB blob did not finish in 240 s. With `core.autocrlf=false` the same file added in 110 s and cloned in 11 s, byte-identical. | A very large raw-data file can be **silently corrupted at `git add`** before the helper ever sees it, and cannot be recovered from git afterwards. | Set `core.autocrlf=false` *before* adding such files (or mark them `-text` in `.gitattributes`), or use the snapshot tool, which always stages byte-exact. The helper warns when it sees a 4 GiB+ pack on Windows. |
| **Deleting history does not free server space immediately.** Removing a pack removes it from the library; the blocks are reclaimed only when the server's garbage collection runs after its retention window. | `gc` removes superseded packs after a day and keeps every reachable object; the server's disk follows when `seaf-gc` runs. | A server-administrator task. |
| **Plain `gc` never removes commits.** It merges small packs and forgets what is old enough. | Objects from deleted branches survive it. | Run `git-remote-seafile gc <url> --full` to move what no branch or tag reaches into a pack that is deleted a month later (it needs room for a second copy). |
| **Merging and `gc` need scratch space.** Measured: scratch about 2x the data, memory about the data size while git maps the packs. | A large manual `gc` can fail late if the temp volume is small. | Point `TMPDIR` / `TEMP` at a volume with 2–3x the repository's packed size. |

#### Servers and libraries

| Limitation | What it means for you | What to do |
| :--- | :--- | :--- |
| **Encrypted libraries are refused.** | The helper stops with a clear message; the server serves their files only after a password the helper cannot supply. | Use an unencrypted library. For at-rest encryption, encrypt the volume or use a tool built for it. |
| **Validated against both editions of 13.0.** The real-server suite runs in CI against CE and Pro 13.0.29 containers and passed by hand before that (CE 13.0.28 before it): round trip, SHA-1 and SHA-256, concurrency, large files, Pro folder permissions. Clustered or object-store backends and releases before 13.0 are *expected* to work on the documented `/api2` surface but are not tested. | A problem on another deployment is not unexpected, just unreported. | Run `git-remote-seafile doctor <url>` first; report what it prints. |
| **On Pro, a folder permission inside a repository is not seen through.** A folder set *invisible* for an account is left out of that account's listing of its parent, and listing it answers 403 (measured on Pro 13.0.29). | `payload gc --payload-delete` refuses for an account that does not own the library. `gc` and `gc --full` run, and leave the deletes of whole folders to the owner. Refs live in the log, not in folders, so a push or fetch is not affected. | Put folder permissions on folders that are not the repository's, and run cleanups as the owner. |
| **The first push to an empty remote decides the object format.** With no refs there is nothing to infer SHA-256 from. | A SHA-256 repository works, but the format is only visible once a ref exists. | None; it is correct after the first push. |
| **A deleted or renamed library is noticed late.** The library id is cached for the process, so the failure appears at the point of use with the server's error. | A confusing 404 rather than "library not found". | Re-run; the cache is per process. |

#### Git features

| Feature | Status |
| :--- | :--- |
| Push options, signed pushes, `followtags` | Not supported; git refuses them before the push. (`--atomic` is supported; the one push option taken is the snapshot tool's own.) |
| `--force-with-lease` | Supported (from the release after 0.9.1; 0.9.1 and earlier rejected it as non-fast-forward). The helper accepts git's `cas` option, so a push may rewrite history over exactly the value you last saw and is refused as `stale info` if the remote moved. |
| Shallow (`--depth`) or partial (`--filter`) clones | The helper installs every remote pack whatever git asked for, so these options do not reduce what is downloaded. |
| `git lfs` | Supported through the custom transfer agent; with several remotes, `lfs-setup` selects it for the `seafile://` ones only; one remote with two addresses splits objects (see §8.5 and §11.1). |
| Hostile repository config | `seafile.gittimeout` is read only from system/global git config and the environment; a repository's own config cannot weaken it. |

#### Whole-tree snapshots (`git seafile-snapshot`)

| Limitation | What it means for you |
| :--- | :--- |
| No retention or pruning | Every snapshot is kept forever; pruning would rewrite history. Choose the remote knowing it only grows. |
| Secrets are permanent | `.env` and keys are captured by design and Git history is forever. Every run lists the credential-shaped paths; push only to a library only you can read. |
| File modes and symlinks on Windows | The executable bit is not reliably recorded; symlinks restore as text files unless `core.symlinks` is enabled. The snapshot tool's restore reports each such link in a `Warning:` and verifies everything else; any other mismatch stops it. |
| The project's own `.git` | Not in a snapshot: commits, branches, tags and stashes are backed up by pushing the repository (`git push`). |
| Embedded git repositories | The files are captured (ignored ones too); the nested `.git` (history, branches, stashes) is not, so back that up separately. |
| Timestamps and empty directories | Empty directories are not captured. File times are recorded since 0.9.2 (a run that pushes to a `seafile://` remote) in `.seafile-payload/mtimes.json` and applied by a restore; touching a git-stored file without changing it makes no new snapshot, but a **payload** file's time is part of its manifest entry, so touching one does make a new snapshot (it uploads nothing; the snapshot id printed is unchanged because it digests path, size, mode and hash only). Older snapshots and vaults with `snapshot.mtimes=0` restore the checkout time. Directory times are not recorded. |
| Touching a file produces no commit | A heartbeat record of "a backup ran" is not available. |
| Case-insensitive filesystems and long Windows paths | `Foo.txt`/`foo.txt` may not both round-trip; a deep restore destination can exceed 260 characters. |
| Edits that leave no trace in the file's stats | On a filesystem with no change time of its own (FAT/exFAT, some volumes and shares), a same-size in-place rewrite with the old timestamp back defeats change detection; such files get a one-hour trust margin and the run says so. Measured on FAT32 and exFAT (SNAPSHOT.md section 5): Windows' drivers report no change time and round a modification time *up* to an even second, so a file written now can carry a time up to 2 s ahead (git then treats it as racy, and a same-size edit right after a snapshot is still caught); the Linux drivers renumber inodes on a remount or a trimmed cache, which makes every payload file be hashed again, and the run says that is why. On Windows, writes through a memory-mapped view (numpy `memmap`, SQLite/LMDB) leave *every* timestamp untouched on NTFS. `--rehash` re-reads the bytes; a writer like that should be `--exclude`d or stopped. |
| Paths behind a Windows junction | A junction (`mklink /J`, used by pnpm and some caches) is not followed: the paths behind it are **not captured**, and the run reports them. Move the target inside the tree or `--exclude` the junction. |
| Large payloads | The vault turns compression off and raises the big-file threshold after sampling, so a 20 GB tree stages at disk speed. A very large file that *changes* adds its own size to the remote per change until a merge: run `git-remote-seafile gc <url>` from time to time (it merges small packs once there are enough, and forgets what is old enough). |
| Very large trees (measured) | A 1,000,000-file tree makes a ~156 MB manifest, parsed in ~6 s with a ~600 MB transient memory peak at restore; the retention mark list is ~88 bytes an object, and the tool refuses to read it past ~750,000 marked objects (64 MiB). `--exclude` the bulk before that. |

The full snapshot caveat list, with the reasoning, is in [SNAPSHOT.md](SNAPSHOT.md) §8.

---

## 15. Whole-Tree Snapshots (`git seafile-snapshot`)

This chapter has its own guide: **[SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md)**. A file your `.gitignore` excludes never enters a commit, so no remote helper can carry it (`.env`, a local database, build output); `git seafile-snapshot` captures the working tree as it lies on disk, ignored files and all, into byte-exact, versioned snapshots in a Seafile library. It does **not** hold the project's own `.git` (commits, branches, stashes): push the repository as well. It ships in the same package and version as the helper. The first run needs one argument and later runs none:

```bash
cd ~/code/myproject
git seafile-snapshot            # snapshot into ~/code/myproject-vault and push it to Seafile
git seafile-snapshot --dry-run  # preview: nothing is pushed
```

Earlier releases' notes cite this chapter by number; this is where each section went:

| Was in this guide | Now |
| :--- | :--- |
| 15.1 The vault | [SNAPSHOT_GUIDE.md section 1](SNAPSHOT_GUIDE.md#1-the-vault) |
| 15.2 Capturing a snapshot | [SNAPSHOT_GUIDE.md section 2](SNAPSHOT_GUIDE.md#2-capturing-a-snapshot) |
| 15.2.1 What is *not* excluded by default | [SNAPSHOT_GUIDE.md section 2.1](SNAPSHOT_GUIDE.md#21-what-is-not-excluded-by-default) |
| 15.3 Byte-exactness, and why it needs enforcing | [SNAPSHOT_GUIDE.md section 3](SNAPSHOT_GUIDE.md#3-byte-exactness-and-why-it-needs-enforcing) |
| 15.4 Restoring and verifying | [SNAPSHOT_GUIDE.md section 4](SNAPSHOT_GUIDE.md#4-restoring-and-verifying) |
| 15.5 What the tool refuses to do | [SNAPSHOT_GUIDE.md section 5](SNAPSHOT_GUIDE.md#5-what-the-tool-refuses-to-do) |
| 15.6 Several machines, one vault | [SNAPSHOT_GUIDE.md section 6](SNAPSHOT_GUIDE.md#6-several-machines-one-vault) |
| 15.7 What it costs | [SNAPSHOT_GUIDE.md section 7](SNAPSHOT_GUIDE.md#7-what-it-costs) |
| 15.8 Keeping the vault small | [SNAPSHOT_GUIDE.md section 8](SNAPSHOT_GUIDE.md#8-keeping-the-vault-small) |
| 15.9 Large payloads: payload mode | [SNAPSHOT_GUIDE.md section 9](SNAPSHOT_GUIDE.md#9-large-payloads-payload-mode) |

---

## 16. Acknowledgments & Inspirations

`git-remote-seafile` builds upon pioneering concepts and implementations in the Git remote helper and cloud storage ecosystem:
- [git-remote-dropbox](https://github.com/anishathalye/git-remote-dropbox) by Anish Athalye: The landmark implementation that demonstrated transparent Git packfile transport and distributed locking over cloud storage APIs.
- [git-remote-gcrypt](https://spwhitton.name/tech/code/git-remote-gcrypt/) by Joey Hess: Pioneered decentralized, encrypted, push-to-anything Git remotes.
- [git-remote-s3](https://github.com/jason-riddle/git-remote-s3): Git remote helper for Amazon S3 object stores.
- [Git Remote Helpers Protocol Specification](https://git-scm.com/docs/git-remote-helpers): Official Git documentation on building custom remote helpers (`git-remote-helpers(7)`).
- [Git LFS Custom Transfer Agent Protocol](https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md): Official Git LFS specification for line-based stdio custom transfer agents.
- [Seafile Web API v2](https://manual.seafile.com/develop/web_api_v2/): The underlying REST API provided by Seafile Ltd.

---

## 17. AI Disclosure & Authorship

See [AI Disclosure & Authorship](README.md#ai-disclosure--authorship) in the README.
