# git-remote-seafile User's Guide

`git-remote-seafile` is a transparent Git remote helper that allows you to use any private Seafile server (Community Edition or Professional) as an authentic Git remote.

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
10. [Remote Packfile Compaction & Auto-GC (`git-remote-seafile gc`)](#10-remote-packfile-compaction--auto-gc-git-remote-seafile-gc)
11. [Git LFS (Large File Storage) Integration](#11-git-lfs-large-file-storage-integration)
12. [Multi-User Distributed Locking](#12-multi-user-distributed-locking)
13. [Desktop Integration & Path Helper](#13-desktop-integration--path-helper)
14. [Troubleshooting & Diagnostics](#14-troubleshooting--diagnostics)
15. [Whole-Tree Snapshots (`git seafile-snapshot`)](#15-whole-tree-snapshots-git-seafile-snapshot)
16. [Acknowledgments & Inspirations](#16-acknowledgments--inspirations)
17. [AI Disclosure & Authorship](#17-ai-disclosure--authorship)

Other guides: [SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md) (whole-tree snapshots), [AUTOMATION.md](AUTOMATION.md) (running it from cron, CI or an AI agent: the exit-code and `--json` contract, and what an agent may run without asking), [UPGRADING.md](UPGRADING.md) (what changes between releases), [RUNBOOK.md](RUNBOOK.md) (recovery), [SECURITY.md](SECURITY.md) (credentials and threat model).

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
        └── /myproject/               <-- Clean, bare Git packfiles and refs stored on the server!
```

With `git-remote-seafile`, your local repository operates completely free of cloud sync daemons. When you run `git push`, the helper bundles your commits into compressed Git packfiles and transfers them directly to your Seafile server over HTTP/HTTPS Web API v2 (`/api2/`)—exactly like pushing to GitHub or GitLab.

### 2.2 Step-by-Step: Migrating an Existing Synced Project

If you currently have a project inside a Seafile-synced directory, follow these steps to migrate it safely:

1. **Pause or finish sync**: In the Seafile desktop client, ensure the library is done syncing, or right-click the library and select **Disable auto sync**.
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
   git push -u origin main
   ```
7. **Re-enable sync**: In your Seafile desktop client, re-enable auto sync. Your active working files and `.git/` folder are now completely isolated from sync interference!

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
- **The Consequence**: Pushing uploads bare Git packfiles and refs (`objects/pack/`, `refs/heads/main`) to the server. The desktop sync client would see these files on the server and download them directly into your working copy, corrupting your index, spraying bare packfiles across your project, and creating sync conflicts.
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
git-remote-seafile check-safety seafile://Documents/seafile-git/myproject
```

#### ⚙️ Bypassing Safety Checks (CI / Headless Environments)
In automated CI runners or headless servers without a local desktop client, safety checks gracefully pass automatically. If you ever need to manually bypass checks:
- **Environment variable**: `export SEAFILE_SKIP_SAFETY_CHECKS=1` (or `$env:SEAFILE_SKIP_SAFETY_CHECKS="1"` on Windows)
- **Git configuration**: `git config seafile.skipsafetychecks true`

---

## 3. Comparison With "Move Code Out + Git Remotes"

How this helper compares with pushing to GitHub/GitLab/Gitea, and a decision guide for which to use, is in [ALTERNATIVES.md](ALTERNATIVES.md). Short version: use a Git forge for collaboration features; use this helper when the code must stay on infrastructure you control and the Seafile server is already where your data lives. The two combine (dual remote, §8.5).

## 4. Alternative Workarounds and Why They Fail

The six alternatives people reach for first — a live working tree in a synced folder, pausing sync, `seafile-ignore.txt`, generic cloud sync, bundles in synced folders and bare repositories in synced folders — are analysed in [ALTERNATIVES.md](ALTERNATIVES.md). None of them removes the underlying conflict between a sync daemon and Git's file churn (§2); this helper does by keeping the working tree out of the synced folder.

## 5. Installation

### Requirements
- Python 3.10+
- Git 2.20+ (with Git 2.34 to 2.36, use this helper at v0.10.20 or later)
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
uv tool install git+https://github.com/tkittich/git-remote-seafile.git@v0.10.21
# or
pipx install git+https://github.com/tkittich/git-remote-seafile.git@v0.10.21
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

Upgrade by reinstalling. There is no migration step and no state stored outside your libraries:

```bash
# installed with uv or pipx: repeat the install command with --force
uv tool install --force git+https://github.com/tkittich/git-remote-seafile.git@v0.10.21

# installed from a checkout:
cd /path/to/your/checkout
git pull
pip install -e .
```

What may change for you in each release (newest first) is in **[UPGRADING.md](UPGRADING.md)**; none of it needs a migration. The two facts below are about running a fleet, so they stay here.

Two compatibility facts are worth knowing before upgrading a fleet:

- **v0.7.0 removed the legacy lock protocol outright.** The `.git-lock.json` single-file lock was replaced by the `.git-lock.d/` ticket queue, and the helper no longer looks for, or deletes, an old mirror — a leftover `.git-lock.json` is harmless clutter you can delete by hand. Do not run a v0.1–v0.3 helper against the same repository as a v0.7.0+ one: those clients predate the ticket protocol and cannot see its locks.
- **v0.8.4's lock grant marker is a fleet property.** The marker stops a later arrival from preempting a live holder, but only once **every** client pushing to that repository is on v0.8.4 or later. A newer client will not preempt an older holder; an older client ignores the marker and can still preempt a newer one. Upgrading one machine is not the same as being protected.

There is no `protocol: 2` marker file in a repository to make old and new clients refuse each other, so a mixed fleet is a matter of discipline rather than enforcement.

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

**The easy way:** run `git-remote-seafile login`. It asks for the server, your username and password (and a two-factor code if the server wants one), gets a token from the server's own token endpoint and writes this file with owner-only permissions. The password is read from the terminal, sent once and never stored; plain `http://` servers other than localhost are refused, since the password would travel readable. The file holds one account, so logging in to a second server replaces the first (with a note). By hand:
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

> **Scoping note**: `SEAFILE_TOKEN` is only used when `SEAFILE_SERVER` is also set, and only
> when it names the same server as the remote URL. A token set on its own is **ignored**, with a
> note on `stderr` explaining why — a URL can name any server, and a token sent to one it was never
> meant for is a credential leak. Always set both variables together. The same rule applies to
> `~/.git-seafile.json`: a `token` with no `server` beside it in the same file is not used.

### Verifying Authentication
Run the built-in diagnostic check:
```bash
git-remote-seafile check-auth
```
Expected output:
```text
Authenticated successfully with https://seafile.example.com as user@example.com
```

### First-Use Check (`doctor`)
Checks everything a first push depends on, in order, and stops at the first failure:
```bash
git-remote-seafile doctor seafile://code/myproject
```
It reports the login, **how the URL was interpreted** (server, library, path), the safety guards, a write-and-delete probe inside the repository path, and a walk of that path for **Seafile conflict copies** (a copy under `refs/` stops `gc` for good; the check lists them and fails until they are resolved, [RUNBOOK §5](RUNBOOK.md)). With no URL it checks only the login.

```bash
git-remote-seafile doctor seafile://code/myproject --create-library
git-remote-seafile doctor seafile://code/myproject --set-history 30
```
`--create-library` creates the library when it does not exist, unencrypted and with 30 days of history (without the flag, doctor on a terminal asks; a script gets a hint). `doctor` also reads the library's history setting and prints a `Warning:` when it keeps everything (removed packs then stay on the server) or nothing (no undo for a mistaken `gc`); `--set-history DAYS` changes it. See [8.0.1](#801-library-history-setting).

```bash
git-remote-seafile doctor seafile://code/myproject --upload-limit
```
You rarely need it first: a push whose pack the server refuses (HTTP 413, or a connection closed mid-upload) now removes what it uploaded, rebuilds with a cap half the size, and tries again, up to six times; after a 413 it keeps four fifths of the cap that worked (the fifth doctor leaves to spare for the request's own overhead) as `remote.<name>.seafilegcmaxpackmib` in that repository's git config (beside the remote that refused, so another remote of the same repository keeps its own cap; a push by URL has no remote name and keeps nothing) and prints a `Notice:`. A closed connection alone is retried the same way but not remembered, since it may have been the network. `--upload-limit` is how you find the exact number.

`--upload-limit` also measures **the largest single upload the server accepts**. The default pack cap (`seafile.gcmaxpackmib`, 1 GiB) is one deployment's number: a reverse proxy with a smaller body limit (nginx's `client_max_body_size`) turns every large push into a failure after the lock is taken. The probe uploads zeros into a scratch folder under the repository path, largest first (one upload in the usual case where nothing limits it, then a search between 1 MiB and the largest body tried), deletes them, and prints the cap that fits with a fifth to spare: `git config seafile.gcmaxpackmib 76`. It exits 1 when your cap is larger than the limit. `--max-mib N` lowers the largest body tried (default 1023: from 1 GiB the client sends 128 MiB chunks, a different request). A proxy usually answers 413 and closes the connection while the body is still being sent, so the log of tries may say "the connection was closed during the upload" instead of a status; that is a refusal too. A limit below 128 MiB also refuses the chunks, and a file of 1 GiB or more cannot then be pushed at all; the probe says so. The same limit also stops a single object larger than it but smaller than 1 GiB: splitting packs cannot divide one object, and chunked upload starts only at 1 GiB, so such a push fails (loudly, before any ref is written) until the server's limit is raised. Measured on the author's server (CE 13.0.28): 1023 MiB accepted in one upload.

### Output and Exit Codes
Every subcommand follows one convention, so scripts can rely on it:

| | |
|---|---|
| stdout | The command's result or report, including the verdict of a report command (`doctor`'s `[FAIL]`, `check-safety`'s `[BLOCKED]`, `lock-status`'s `LOCKED`). |
| stderr | Usage errors, failures that prevented a result, and warnings. |
| exit `0` | Done, or nothing to do. |
| exit `1` | The command ran and the answer is "no", or it failed. |
| exit `2` | The command line was wrong (missing operand, unknown command). |

### Behavioural Configuration

| Git config key | Environment variable | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `seafile.skipsafetychecks` | `SEAFILE_SKIP_SAFETY_CHECKS` | `false` | Bypass the pre-flight guardrails (Trap 1, Trap 2, root pollution). |
| `seafile.gittimeout` | `SEAFILE_GIT_TIMEOUT` | `300` | Seconds one git subprocess may run before it is killed. Raise it when a multi-GB push, fetch or `gc` times out (system/global scope or environment only). |
| `seafile.autogc` | — | `true` | Automatically tail-merge the remote's small packfiles after a push, once their threshold is reached. Set `false` to be told instead. |
| `seafile.gcthreshold` | — | `20` | Count of *small* packfiles at which the `gc` tip appears (or auto-GC triggers). Large packs never count toward it. |
| `seafile.gcmaxpackmib` | — | `1024` | The largest pack the helper writes, in MiB (`pack-objects --max-pack-size`, for pushes, tail merges and full `gc`): a bigger push arrives as several packs. `remote.<name>.seafilegcmaxpackmib` sets it for one remote and wins over this key; the helper writes that one itself after a refused upload. Packs at least half this size count as full and are left where they stand by tail merge. The automatic run's download budget is 2 × this (2 GiB at the default); above it the run merges only the smallest packs that fit, and defers to a manual `gc` only when not even two do. On a slow link the budget is lower still: when the push that triggered the run uploaded at least 8 MiB, it is capped at what that measured rate moves in 150 seconds each way (150 MiB at 1 MiB/s). A single object larger than this still becomes one larger pack (uploaded in chunks); the cap bounds everything else, which keeps each upload and each merge short. One tested server accepted 1.75 GiB in a single request and reset 2 GiB. |
| `seafile.forcefilehost` | `SEAFILE_FORCE_FILE_HOST` | `false` | Force download/upload links onto your server's **host** (a wrong scheme on the same host is always corrected). |
| — | `SEAFILE_STRICT_REFS` | unset | Set to `1` by a caller that decides what to *delete* from what it fetches (the snapshot tool's `--payload-gc`): the listing then fails, instead of warning and leaving out a ref whose file cannot be read. Not a setting to put in your shell profile. |
| `seafile.locktimeout` | — | `60` | Seconds to wait for the remote lock *since the queue last moved or its holder last renewed*: a push behind a large upload, or behind several others, can wait longer in total (capped at the larger of 10 x this and 120 s). The check runs between steps, so "locked" can arrive up to one settlement window (the length of this client's own ticket upload, at most 10 s) after the value you typed. |
| `seafile.locklease` | — | `60` | Duration in seconds before an inactive lock lease is considered expired. At most `900`: a larger value is lowered to it with a warning (0.10.18). |

`git-remote-seafile config` prints this table for your machine: each setting, the value in force and where it comes from (the environment, your git config, or the default).

```bash
# Examples
git config seafile.autogc false
git config seafile.gcthreshold 25
git config seafile.forcefilehost true
git config seafile.locktimeout 30
git config seafile.locklease 120

# The two trusted-scope keys are set globally, not per repository:
git config --global seafile.skipsafetychecks true
git config --global seafile.gittimeout 1800
```

> Values that would defeat the mechanism outright are refused with a stderr warning and the documented default is used instead: a negative `seafile.locktimeout`, a zero or negative `seafile.locklease` (which would expire every lock immediately), a `seafile.gcthreshold` below 1 (which would compact on every push), a `seafile.gcmaxpackmib` below 1 (which would make even the large consolidated packs movable), and a `seafile.gittimeout` that is not a positive number of seconds (which would kill every git command outright).
>
> **Retired keys.** `seafile.locksettle` (the settlement window is one second, longer on a slow link — it follows this client's own ticket upload, up to ten seconds — and it is a race guard, and the only thing switching it off bought was a second per push) and `seafile.gcmaxmib` (the download budget is now 2 × `seafile.gcmaxpackmib`) are no longer settings. A value still present in your git config is ignored without a message (releases 0.8.8 to 0.9.2 reported it once per push).

**`seafile.skipsafetychecks` and `seafile.gittimeout` are read from the trusted scope only** — the environment, or the system and global git config. A repository shipping either key in its own `.git/config` is ignored, because a repository that could disarm a guardrail or raise a safety ceiling is a repository that has taken away the protection those settings exist to provide. See [RUNBOOK.md](RUNBOOK.md) §7 for what the timeout bounds and when to raise it.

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
| `NO_PROXY` | Comma-separated hosts that bypass the proxy; **include your Seafile host** if it is internal |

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
   or from `SEAFILE_SERVER`, because both name the same host and port.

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
| **Keep full history** | Every deleted pack, merged-away pack and removed payload object stays on the server's disk forever. | Avoid for remotes: the history view is also noisy, because each push is about 13 entries (ticket create/renew/delete, pack, index, ref). |

Why not full history: Git already records the history of what you store, so the library's own history only duplicates it. What it *does* keep is everything the tool later removes. A tail merge or `gc` deletes the packs it merged; `--payload-gc --payload-delete` deletes unreferenced objects; a snapshot vault that rewrites history leaves old packs behind. With full history none of that space comes back, however many times you compact.

Why not no history, for data you care about: the server's history is the only undo for an operation that went wrong *outside* Git: a `gc` interrupted at the wrong moment, a `--payload-delete` run against the wrong remote, a client that ignored the lock and overwrote a ref, or an `unlock`/web-UI delete by mistake. Seven days costs little and covers a weekend and a slow reaction.

Things to know:

- **The setting is per library, and changing it is not retroactive on disk.** Space is reclaimed when the history it protected has expired *and* the server's garbage collection (`seaf-gc`) has run, which is an administrator task. Deleting data frees the library's *quota* at once; the disk follows later.
- **It does not replace backups.** It is a safety net for days, not a retention policy. Payload retention (`--payload-gc`, `--payload-grace-days`, `--payload-keep`) is separate and works at the application level.
- **A server administrator may restrict the choices**, or set a default for new libraries. Check an existing library before first use; a library created long ago may be on full history.
- **Encrypted libraries** are refused by the tool whatever their history setting.

### 8.1 Push an Existing Project to Seafile
```bash
cd C:\code\myproject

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
> **A `--depth` or `--filter` clone is a full clone, and says so.** The helper does not implement Git's `depth` or `filter` options (nor `--shallow-since`, `--shallow-exclude`, `--deepen`, `--refetch` or `-4`/`-6`). Git carries on without them, so the helper prints a `Note:` naming what was ignored: `git clone --depth 1 seafile://…` and `git clone --filter=blob:none seafile://…` cost exactly what a plain clone costs. Nothing is broken; nothing is smaller either. What the helper does handle is a repository that is shallow or partial for some *other* reason (cloned from a different remote, restored from a bundle): the fetch-skip optimisation reasons from tip-commit presence, which implies a complete object store only in a full clone, so the helper withholds the skip there and fetches the pack instead of leaving `git checkout` to report missing objects.

> [!NOTE]
> **Symlinks survive the repository, but not every Windows checkout.** A symlink is an ordinary tree entry — mode `120000`, with the link target stored as the blob's content — so packfiles carry it verbatim and a clone on Linux or macOS reproduces real links. Windows is the exception: unless `core.symlinks` is enabled (Developer Mode, or an elevated process), Git checks a link out as a **regular text file whose contents are the target path**. The repository is unaffected and `git status` stays clean, because Git knows the entry is a link; only that working tree differs, and a clone on a symlink-capable machine gets the links back (`git seafile-snapshot --restore` reports such links in a `Warning:` and goes on; see SNAPSHOT_GUIDE.md). Nothing in the helper needs to special-case this — there is no symlink code in it, because a packfile never had a link to preserve.

### 8.3 Normal Fetch, Pull, and Push
All standard Git commands work transparently:
```bash
git pull origin main
git push origin feature-branch
git push origin :old-branch   # Deletes remote branch
```

`--dry-run` works too, and it is genuinely read-only: the helper reports which
refs would move without acquiring the push lock, building a packfile, or writing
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
> **If you also use Git LFS, a dual remote splits your objects.** `lfs.standalonetransferagent` is not scoped to a remote, so large files keep going to Seafile while the commits go wherever you push — leaving LFS pointers on GitHub with no objects behind them. See §11.1 for the scoped form that fixes it.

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
   > avoids the situation (the lock, then an update the server refuses if the branch
   > changed, and a read-back — and a
   > check of the directory for conflict copies after every ref write,
   > `DESIGN.md` §3.3), and why a bypassed lock shows up as a warning naming the
   > copy rather than as a silent loss. Six clients pushing at once through the
   > lock produced no copies.

### What is safe, and the recommended setup

A Seafile server stores files and runs no git. It has no "change this only if nothing else has changed", it can be answered through a cache or a lagging cluster node, and a request can arrive after the client gave up on it. The lock described above is a file that clients agree to respect: it prevents most collisions and is **not** a guarantee. "Safe" below means no way to lose data is known, not that one is proved.

**Recommended setup:**

- **Several people can push**, also at the same moment: the lock makes them take turns, and a branch that changed since a push looked at it is not overwritten, whatever happened to the lock. Deleting a branch has only the lock (see [LIMITATIONS.md](LIMITATIONS.md)).
- **Connect directly to one Seafile server**, with no caching proxy in front of the API or file downloads (the tool asks for fresh answers; a cache that ignores that still breaks the lock). Single CE and Pro 13.0 containers are what has been tested; clusters and other storage backends have not.
- **Keep library history** (a period of days, or everything; section 8.0.1). It is the only undo on the server. With "Don't keep history" a loss is final.
- **Keep another full clone** somewhere else. Any complete clone can push lost commits again.
- **Upgrade every machine** that uses a repository. With several people, use v0.10.14 or later everywhere: an older client can overwrite another's push after a stall. One older than v0.10.9 also brings back a push that deletes every branch under a folder.

| What you do | Safe? |
|---|---|
| `clone`, `fetch` | Yes: they delete nothing. An old answer from a cache can make one fail or show an older state. |
| `push`, also several at the same time | Yes under the setup above: pushes take turns, and each branch update is conditional on the server. |
| A push that stalls (a dead network, a machine that sleeps) | It does not overwrite a branch that changed meanwhile: it is answered `fetch first`. It **can** bring back a branch deleted meanwhile. |
| A push answered from a cache | **Not guaranteed**: one branch update can be lost. Its commits stay in the pusher's clone, and `gc` does not remove them from the remote. |
| `gc`, `gc --tail`, automatic tail merge | Yes: they remove no object. |
| `gc --prune` | Sets aside, and a later run drops. A branch deleted by mistake is gone after the grace period and one more run; a push stalled longer than the grace period is not covered. |
| `push origin :branch` (deleting a remote branch) | Refused if somebody pushed to the branch since your push began. **Not guaranteed** if the request itself is delayed or repeated on the way: it can remove a branch pushed again in the meantime. |
| `unlock --force` | It refuses when a push renews the lock while it watches (one lease). A push stalled for a whole lease still looks abandoned. |
| Git LFS upload | Yes under the setup above. From v0.10.18 two machines repairing one damaged object at once both write the same verified bytes. |
| `git seafile-snapshot payload gc` with deletion | Yes beside other machines, when every machine that runs it is v0.10.10 or later. An older one can remove an object another machine has just reused. From v0.10.11 it also stops after a branch or tag was deleted or moved. |

### Supported setups

| Setup | Status |
|---|---|
| One Seafile server (CE or Pro 13.0), reached directly; one person or several, including pushes at the same moment | Supported |
| The lock under unusual conditions | Not an absolute guarantee (see above) |
| A cluster of several Seafile nodes, or another storage backend | Untested |
| A caching proxy in front of the API or file downloads | **Not supported**: it can let two pushes both hold the lock |
| Seafile desktop sync on the library that holds the remote | **Not supported**: the sync client rewrites files underneath git |
| Clients older than v0.10.9 on the same repository | **Not supported** |
| Editing, deleting or restoring the repository's files in the web interface while it is in use | **Not supported** |

---

## 10. Remote Packfile Compaction & Auto-GC (`git-remote-seafile gc`)

Each `git push` uploads a small `.pack` file containing the newest commits. Over time (e.g. after 50+ pushes), cloning may download dozens of small packfiles.

### 10.1 Manual Compaction
You can compact all packfiles on Seafile into a single optimized, delta-compressed packfile at any time:

```bash
git-remote-seafile gc seafile://code/myproject
```

- **Options**: `--min-packs N` (default: 2) — only repack if at least $N$ packfiles exist.
- **Run it as the library's owner on Seafile Professional.** A folder permission can hide refs from another account (an *invisible* folder is left out of its listing), and gc mirrors only the refs it lists, so for an account that does not own the library gc refuses before touching anything. `--allow-non-owner` compacts anyway: pass it only when no folder permission applies to that account.
- **`--tail`**: run exactly what `seafile.autogc` runs (§10.3) — merge only the small packs, leave large ones where they are, prune nothing — so you can try, time or schedule the automatic tier by hand. It honours the same threshold and download budget; "skipped" is a normal answer.
- **Scratch space is checked first.** gc downloads every pack into the temporary directory and writes the repacked one beside it, so it needs about twice the packs' size free there; when that is not free it refuses before downloading anything and says how much it needs (`TMPDIR`, or `TEMP` on Windows, moves the scratch elsewhere). `--allow-low-disk` starts anyway. `gc --tail` and `repair` check the same way (the tail merge asks for up to three times the packs it merges, because its read-back downloads the merged pack beside them); the automatic tail merge after a push just skips.
- Automatically locks the remote repository during compaction to prevent push conflicts; the lock lease is refreshed during pack downloads, and ownership is re-validated before the deletions begin *and again before each obsolete pack is removed*.
- **Exit codes**: `0` on success and on a benign skip (fewer than `--min-packs` packfiles), `1` on a failed compaction (download error, size mismatch, invalid pack name) — safe to gate a scheduled CI job on.
- **Off-namespace refs are refused.** The compaction mirror carries only `refs/heads` and `refs/tags`; if the library holds refs anywhere else under `refs/` (hand-created `refs/notes/...`, another tool's refs) — or a ref name git could not honour — gc refuses *before downloading anything*, naming the offending refs: it cannot mirror them. (A full gc keeps every object, so nothing of theirs would be lost.) Move such refs into `refs/heads` or `refs/tags` first.
- **Obsolete packs are deleted only after the consolidated packfile is verified.** The remote pack directory is listed again and every new `.pack`/`.idx` must be present at the size it has locally, and each is then downloaded once and compared by SHA-256 with what was uploaded (about 0.015 s per MiB, under the lock already held). An upload that returned success is not evidence that the bytes are there — a truncated write, a quota error a proxy answered `2xx`, and an `.idx` that never landed all look identical from the client — and what gc deletes are the packfiles the repository is *currently* served from. When the check cannot be satisfied (a file missing, a size that disagrees, or a listing that fails) gc refuses, names what it could not verify, and leaves every old packfile in place: until the new ones are proven present, they are still the only complete copy. Deletions that fail individually are named on stderr and in the result summary and simply remain for a later `gc` run. If ownership is lost part-way through the deletions, the run stops there, reports it, and leaves the rest — the consolidated packfiles are already verified by that point, so nothing is lost. That outcome is reported as `status: "incomplete"` and the command exits non-zero rather than printing a plain success, so a scheduled job can tell it from a compaction that finished; the leftovers are unreferenced and a later `gc` removes them.
- **Scratch space**: compaction downloads the remote's packfiles, repacks them, and re-uploads the result, all under the system temporary directory. Point `TMPDIR` (Linux/macOS) or `TEMP`/`TMP` (Windows) at a volume with room for roughly 2–3× the repository's packed size before compacting a large library; otherwise the run fails late, after it has already taken the lock.

#### Removing what no branch or tag reaches: `--prune`

`gc` and the tail merge remove no object. To shed deleted branches and rewritten history:

```bash
git-remote-seafile gc seafile://code/myproject --prune
```

- **Two runs.** The first moves what no branch or tag reaches into `objects/aside/`, which clones do not read. A later run drops it once it is older than that run's `--grace-days` (default 7, at least 1); the number given to the first run is not remembered. A set-aside pack that v0.10.15 or later dropped, and that you restore from the library's trash, waits the grace period again from the run that finds it (not if an older version also prunes this repository). Run it now and then, or from a weekly job; it is never automatic.
- **A branch deleted by mistake is gone from the server** after the grace period and one more run. A run lists the commits it sets aside, and names branches and tags lost since the last run (one made and deleted in between is only in the commit list). To get one back, **push it again** from a clone that has it (do not restore the ref file in the web interface). If no clone has it and it is not dropped yet, download the `.pack` and `.idx` files in the repository's `objects/aside/` folder from the web interface into `.git/objects/pack/` of a clone, run `git branch <name> <commit id the prune run printed>`, and push that branch.
- **A leaked secret must still be changed.** New clones stop receiving it after the first run, but it stays in the library's history and trash until they expire, and in every clone that already has it.
- It stops, deleting nothing, on a numbered or conflict copy of a ref, a ref outside `refs/heads` and `refs/tags`, a ref whose objects are missing, or an unreadable packfile. On Seafile Professional only the library's owner can run it, with no override (a hidden folder would lose its branches), so a group library there cannot be pruned.
- It downloads the whole repository and uploads only what it rewrites.
- Not covered: a push that stalls for longer than the grace period between reading the refs and writing one. Older versions ignore `objects/aside/`.
- If clones fail with a missing object after a prune (a push whose lock did not hold), run `gc --prune` again at once: it brings back what a branch or tag needs.

### 10.2 Automatic Detection & Notification (when `seafile.autogc` is off)
With `seafile.autogc false`, whenever you push, `git-remote-seafile` checks the number of *small* remote packfiles — packs below half of `seafile.gcmaxpackmib` (default 1 GiB, so below 512 MiB). Larger packs are frozen and never counted:
- If the small-pack count reaches **20** (or custom threshold), it prints a non-intrusive tip to your terminal:
  ```text
  Notice: Remote repository has 22 small packfiles (threshold: 20), totaling 0.1 GiB.
  Tip: Run 'git-remote-seafile gc seafile://...' to optimize remote storage,
       or run 'git config seafile.autogc true' to enable automatic tail merge.   (shown at most once a day per remote)
  ```
- Your normal pushes are unchanged by this check: it reads a directory listing and prints a tip, and adds no network round-trip to the transfer. (The one fixed cost on every push is the lock's settlement window — see §12.)

### 10.3 Automatic Tail Merge (`seafile.autogc`, on by default)
`git-remote-seafile` automatically merges small packfiles after a `git push` whenever the threshold is reached. To switch that off and only be told:

```bash
# Disable the automatic tail merge (you will get a once-a-day tip instead)
git config seafile.autogc false

# (Optional) Customize threshold (default: 20)
git config seafile.gcthreshold 25
```

Unlike a full compaction, an automatic run never touches large packs: every pack at or above half of `seafile.gcmaxpackmib` (512 MiB at the default) is frozen where it stands, and only the smaller ones are downloaded, merged into self-contained packs of at most `seafile.gcmaxpackmib` each, re-uploaded and removed. Cost per cycle therefore tracks the small tail — a few megabytes in a typical repository — not the size of your history. If the movable packs total more than 2 × `seafile.gcmaxpackmib` (2 GiB at the default), the run merges the smallest ones that fit that budget and leaves the rest for the next run, so a push never holds the lock for minutes round-tripping more than that (measured: about 0.05 s per MiB on a fast link, so 2 GiB is roughly a minute and a half) and the pack count still falls; only when not even the two smallest fit is the run deferred with a notice. Manual `gc` (§10.1) remains available and is the only tier that re-deltas across the entire history. Two shapes make the pack count grow until you run it: a repository whose pushes each carry a pack above half the cap (every one is frozen, and the once-a-day tip counts only the small packs, so nothing signals it), and one whose small packs always total more than the budget (the merge is deferred, with a notice, on every push).

### 10.4 Multiple Commits, Rollbacks, Branching & Performance Impact

Understanding how `git-remote-seafile` handles complex Git workflows and remote compaction:

#### 1. Batch Commits (Pushing 1 vs. 100 Commits)
- **$O(1)$ Network Overhead**: Whether you push 1 commit or 100 commits at once, Git discovers all reachable new objects and bundles them into **a single `.pack` and `.idx` pair**.
- **Bandwidth Efficiency**: Git applies delta compression across commits locally before upload, minimizing upload size.
- **Latency**: the upload is a fixed 1–2 files regardless of commit batch size, so push time does not grow with the number of commits. A push does carry one fixed cost: the distributed lock's settlement window (§12, one second; longer when this machine's own ticket upload was slower), which is paid before the transfer starts.

#### 2. Rollbacks & Force Pushes (`git reset --hard`, `git push --force`)
- **Fast & Safe**: A force-push (`+refs/heads/main`) updates the remote branch ref to the older commit SHA without uploading any unnecessary packfiles.
- **Storage Lifecycle & Pruning**: The rolled-back commits remain in existing packfiles as *unreachable (dangling) objects*. Compaction (`git-remote-seafile gc`) replaces the remote packfiles with an optimized packfile and **keeps unreachable objects**: it cannot prove that the refs it read are the newest, and removing on an old answer lost data. To shed them, run `gc --prune` ([§10.1](#101-manual-compaction)). Obsolete packfiles are removed from the repository immediately; raw block storage reclamation on the Seafile server requires the server administrator to run `seaf-gc` after the library's history retention window.

#### 3. Branching & Multi-Branch Management
- **Branch Independence**: Every branch has its own ref file (`refs/heads/<branch>`). Pushing a new branch only uploads objects unique to that branch (base commits on `main` are not re-uploaded).
- **Global Cross-Delta Compression**: When compaction runs, `gc.py` discovers **all** remote branches and tags. Objects across all branches are packed together, optimizing deduplication and significantly reducing storage for long-lived feature branches.

#### 4. Auto-GC Performance Trade-Offs (Auto-Compaction vs. Notice Mode)

| Mode | Trigger | Push Latency | Concurrency Behavior | Best Use Case |
| :--- | :--- | :--- | :--- | :--- |
| **Notification Mode (`autogc false`)** | Remote reaches 20 packfiles | **No added delay** | Terminal tip displayed; push never pauses | Daily development, interactive CLI usage |
| **Auto-GC (`autogc true`, default)** | 20 *small* packfiles accumulate | **A bounded tail merge, inline** — only packs below half of `seafile.gcmaxpackmib` move, so duration tracks the small tail rather than the repository; merges the smallest packs that fit 2 × `seafile.gcmaxpackmib` when the tail exceeds it (deferred with a notice only if not even two fit) | Repositories locked via `.git-lock.d/` ticket queue during repack | Fully automated maintenance, solo developers |

**Measured cost** (Seafile CE 13.0.28, one server, small commits; your network will differ):

| What | Measured |
| :--- | :--- |
| An ordinary push | about 2.3 s, nearly all of it the lock's request round trips and settlement window |
| Library history entries per push | about 13 (ticket create/renew/delete, pack, index, ref) — each push is a burst of small commits in the library's history |
| The 20th push with `autogc true` | 6.5 s, and about 65 further history entries (the merge deleted 20 packs and their indexes) |
| A 4 GiB tail merge (9 packs → 4) | 3 min 43 s with the lock held throughout: ~64 s download, ~30 s repack, ~2 min upload; peak scratch 8 GiB (2× the data), peak memory ~4 GiB while git maps the packs |
| Largest single request accepted | 1.75 GiB; a 2 GiB request was reset — hence the pack size cap, and chunked upload (`Content-Range`) for anything over 1 GiB: 2.5 GiB and 5 GiB files were assembled, downloaded and compared byte-identical |

Another client's push arriving during a merge waits for the lock while the merge keeps renewing it, up to ten times `seafile.locktimeout` (10 minutes by default). That is the practical cost of `autogc true` on a busy shared remote, and why the automatic budget is 2 GiB.

> [!TIP]
> **Recommendation**: Leave `seafile.autogc` on (the default): the typical cost is a few seconds on every 20th push, and a remote that is never merged grows without bound. Turn it off (`git config seafile.autogc false`) on a busy shared remote where a ~minute-long merge holding the lock would be disruptive, and run `git-remote-seafile gc --tail` (or a full `gc`) from a schedule instead.

---

## 11. Git LFS (Large File Storage) Integration

`git-remote-seafile` implements the official **Git LFS Custom Transfer Agent** protocol. You can store multi-gigabyte models, datasets, or video assets in Seafile while keeping Git repository history fast and light.

### 11.1 Configure Git LFS in Your Repository
**The easy way:** in the repository, run `git-remote-seafile lfs-setup`. It reads the library from the repository's `seafile://` remote (or from a URL you pass), writes the settings below, and is safe to run again, which is also how you repoint LFS after the remote moves. If the repository has other remotes it leaves `lfs.standalonetransferagent` alone and warns (see the warning below); `--all-remotes` sets it anyway. It also warns when `git-remote-seafile` is not on `PATH` or Git LFS is not installed, and `doctor`, run inside the repository, warns when the LFS settings still name a library the repository's remote no longer does.

By hand, in your local repository:
```bash
# 1. Enable custom transfer agent
git config lfs.customtransfer.seafile.path git-remote-seafile
git config lfs.customtransfer.seafile.args "lfs-transfer seafile://code/myproject"
#    A URL with a space ("My Library") must be quoted inside the value, because
#    git-lfs splits it on whitespace: 'lfs-transfer "seafile://My Library/proj"'.
#    lfs-setup does this for you; lfs-transfer refuses a URL that arrives split.
git config lfs.customtransfer.seafile.direction both
git config lfs.standalonetransferagent seafile

# 2. Track large files
git lfs track "*.bin" "*.weights" "*.mp4"
git add .gitattributes
git commit -m "chore: configure Git LFS for Seafile"
```

> [!WARNING]
> **`lfs.standalonetransferagent` applies to *every* remote, and the destination library is a second setting.** That one line tells Git LFS to use `seafile://code/myproject` for all LFS transfers in this repository, regardless of which Git remote you are pushing to. In a dual-remote setup (§3.3, §8.5), `git push github main` sends the commits to GitHub and the **large files to Seafile** — so the GitHub side holds LFS pointers whose objects it does not have, and a clone from GitHub cannot resolve them.
>
> If this repository has more than one remote, scope the agent to the Seafile server rather than applying it unconditionally:
> ```bash
> # Use the Seafile agent only when the LFS API URL matches; other remotes keep their own LFS.
> git config lfs.https://seafile.example.com/.standalonetransferagent seafile
> ```
> The URL is matched with `git config --get-urlmatch`, so it is the **LFS API server URL**, not the remote's name. Leave the `lfs.customtransfer.seafile.*` settings in place — they define the agent this scoped key selects.
>
> Two things the snippet above does not say. First, `lfs.customtransfer.seafile.args` names the destination library a **second** time, so changing the push remote does not update it; a stale library name there surfaces only when a large file is actually transferred. Second, `lfs.customtransfer.seafile.concurrent` defaults to `true`, so Git LFS runs several agent processes at once — safe here, because each process gets its own scratch directory and transfers a disjoint set of objects, and the LFS path takes no repository lock.

### 11.2 Push and Pull Normally
```bash
git add large_model.bin
git commit -m "feat: add model weights"
git push origin main
```
- Git pushes small commit pointers through `git-remote-seafile`.
- Git LFS invokes `git-remote-seafile lfs-transfer` to stream large binaries directly into the Seafile repository's `/lfs/` storage.
- An object is reported uploaded only once the server lists it at its size; an upload the server (or a proxy) acknowledged but did not store fails with `the server accepted the upload but lists ...`, and pushing again uploads it.

### 11.3 Memory Behaviour on Large Transfers

Transfers are **streamed**, not buffered in RAM:

- **Upload** streams the file in chunks with calculated `Content-Length` via `StreamingMultipartFile` (pure-Python streaming generator), avoiding monolithic multipart RAM buffering. Packfiles generated during `push` are staged directly onto disk inside `.git` scratch storage rather than buffered in RAM, and are cleaned up immediately following transfer.
- **Download** streams responses directly to temporary disk files in chunks (both for LFS objects and Git packfiles during fetch/clone).
- **Smart Pack Fetch Filtering**: During `fetch`, the helper inspects requested commit objects against local availability. If all requested commits already exist locally, remote pack downloads are bypassed entirely.

A multi-gigabyte repository transfer or model therefore does not need multi-gigabytes of RAM.

> [!NOTE]
> Transfers emit standard Git LFS `progress` events during sustained transfers, allowing Git LFS to render incremental progress counters during large uploads and downloads.

---

## 12. Multi-User Distributed Locking

For teams where multiple developers or automated CI/CD runners push simultaneously, `git-remote-seafile` includes an automatic **distributed lease lock**:

> [!IMPORTANT]
> **The lock is cooperative and advisory, not enforced.** Seafile exposes no atomic server-side mutex, so nothing prevents a client that ignores the protocol — or two clients racing on an eventually-consistent directory listing — from both concluding they hold the lock. What keeps a push safe does not rest on the lock: the remote refs are re-read, the fast-forward check runs against those fresh tips, and an existing branch or tag is then written with the server's conditional update (`update-api?head=`), which keeps the other value if it changed meanwhile, and is read back before the push says `ok`. Treat the lock as coordination that makes the ordinary case orderly, not as a guarantee the server enforces.

- **Ticket-Based Protocol**: During every `git push`, the helper writes a unique lock ticket (`.git-lock.d/<nonce>.json`) at the remote repository root on Seafile. A ticket that has been *granted* the lock records that fact (`"holding": true`), and the queue orders granted tickets ahead of every ticket that has merely asked for it.
- **Time decides who waits, never who holds**: among tickets at the same rank the queue falls back to acquisition time — each client's *estimate* of server time, taken from its own clock plus the offset implied by the HTTP `Date:` response header. That estimate is good enough to order a queue and far too coarse to decide ownership: `Date:` has one-second resolution, so two clients routinely disagree by a fraction of a second, and an estimate half a second behind an active holder's is indistinguishable from a genuinely earlier arrival. Before v0.8.4 it was the ordering key, and a newcomer could therefore acquire a lock an active holder was still pushing under. It is no longer the key; it is only the tie-break.
- **Mixed-version fleets**: the grant marker is honoured by v0.8.4 and later, so it takes effect only once every client pushing to the repository is on v0.8.4+. A newer client will not preempt an older holder, but an older client ignores the marker and can still preempt a newer holder. Finish the upgrade across the fleet to get the guarantee.
- **Settlement Window**: A win is confirmed by reading the queue a *second* time, one second later. A single read is not enough to claim the lock: a peer that started before you but is still uploading is invisible to it, so you would both read the queue, both find yourselves first, and both push. The wait gives any in-flight peer time to land, after which both clients compare the same set of tickets and the same one wins. This is the one cost the lock adds to a push, and it is fixed: skipping the re-scan is a trade of a correctness property for a second, so it is not offered as a setting.
- **Legacy Note**: The v0.1–v0.3 single-file `.git-lock.json` mirror was removed in v0.7.0. The ticket queue in `.git-lock.d/` is the only lock protocol; a leftover mirror on the remote is ignored (delete it by hand if you like). Do not mix this version with a v0.1–v0.3 helper on the same repository.
- **Dead Local PID Fast-Reclaim**: If an active lock belongs to the current machine (verified via hostname and machine hardware/container network identifier) and the holding process has crashed or exited, the helper detects the dead PID and immediately reclaims the lock without waiting for the timeout. (The machine identifier derives from the hardware MAC: in VMs or containers that randomize it per boot, a rebooted holder is no longer recognized as local, so reclaim falls back to normal lease expiry — safe, just slower.)
- **In-Transfer Lease Renewal**: During active multi-gigabyte packfile uploads, packfile downloads, and remote compaction, `git-remote-seafile` automatically refreshes the lock lease every 20 seconds of sustained transfer progress without spawning background daemon threads. Local compute phases (pack generation and `git repack`) renew from inside the phase, so a pack build longer than the lease keeps it; a lease proven lost mid-upload stops the upload rather than streaming a doomed push. Before any destructive step (ref writes, ref deletion, obsolete pack deletion) the client re-validates its hold two ways — that its lock ticket is still its own, and that no other active ticket has been granted the lock ahead of it. A lease that lapsed and was taken over is refused as `another client took over the lock`; a ticket that was overtaken while still alive is refused as `another client was granted the lock while this ticket was still held`.
- If another developer is pushing, subsequent pushes wait in a queue. The wait is `seafile.locktimeout` (60 s) counted from the last time the queue moved or the holder renewed its ticket, so neither a draining queue nor one large push ends in "locked"; a holder that shows no sign of life still times out after that, and nothing waits past the larger of 10 x the timeout and 120 s.
- **Lease Safety**: If a client crashes or loses power mid-push, the lock automatically expires after 60 seconds (configurable via `seafile.locklease`), preventing permanent repository deadlocks.

### Inspecting Lock Status (`lock-status`)
Check whether a remote repository is currently locked:
```bash
git-remote-seafile lock-status seafile://code/myproject
```
Example outputs:
```text
Repository at seafile://code/myproject is LOCKED:
  Owner    : 1a2b3c4d
  Machine  : workstation-1
  PID      : 12345
  Nonce    : e6b1f24d78a945b0
  Protocol : ticket
  Expires  : in 42s
```
(The owner is the first 8 hex digits of a SHA-256 hash of the account token — a stable identifier that never reveals the token itself.)
A winning ticket from a client older than v0.8.4 — or one left behind by an abandoned queue — carries no grant marker, and the output says so with an extra line:
```text
  Granted  : not marked -- a pre-v0.8.4 ticket, or an abandoned queue that --force would clear
```
That is not an error in itself, but it does mean the marker-based protection is not in force for this lock, so a concurrent push is worth ruling out before trusting it.
If every ticket in the queue has expired (its holder crashed and the lease ran
out), the holder is still shown but flagged as stale — a plain push would reap
it and take the lock without any intervention:
```text
Repository at seafile://code/myproject is LOCKED:
  State    : STALE -- the ticket's lease has expired, so a plain push would reclaim it
  Owner    : 1a2b3c4d
  Machine  : workstation-1
  PID      : 12345
  Nonce    : e6b1f24d78a945b0
  Protocol : ticket
  Expires  : in 0s
```
or when idle:
```text
Repository at seafile://code/myproject is UNLOCKED.
```

### Breaking or Clearing a Lock (`unlock`)
Release a stale lock held by your machine, or forcibly break an abandoned lock:
```bash
# Release cooperative lock held by your machine/account
git-remote-seafile unlock seafile://code/myproject
# Output: Unlocked repository at seafile://code/myproject.

# Forcibly break an abandoned lock (emergency recovery). It first watches the lock
# for up to its lease (60 s by default) and deletes nothing if a push renews it
git-remote-seafile unlock seafile://code/myproject --force
# Output: Forcibly unlocked repository at seafile://code/myproject.

# When there is no lock at all, it says so rather than claiming success:
# Output: Repository at seafile://code/myproject is not locked; nothing to release.
```

Both forms accept the flag before or after the URL, and `--help` prints the syntax.

---

## 13. Desktop Integration & Path Helper

If you have a local folder synced via the Seafile desktop client, you can convert its filesystem path to the exact `seafile://` remote URL:

```bash
git-remote-seafile desktop-url "C:\path\to\synced-library\myproject"
# Output: seafile://https://seafile.example.com/<library id>/myproject
# (the library's id, not its name, so the URL still works if the folder or library is renamed;
# a library's top folder has no URL of its own: the one printed means the library's default
# folder /git-repo, and a note says so)
```

An official Qt desktop client patch is also provided in `contrib/seafile-client-context-menu.patch` to add *"Copy Git Remote URL"* directly into the Seafile desktop applet's right-click menu.

---

## 14. Troubleshooting & Diagnostics

### Test Remote Connection
Inspect repository references without cloning:
```bash
git-remote-seafile test seafile://code/myproject
```

### Deeper Recovery

The table below covers the common failures. For a repository that is unreadable, a lock held by a machine that no longer exists, half-uploaded packfiles, or conflict artifacts inside `refs/`, see [RUNBOOK.md](RUNBOOK.md) — it gives the diagnosis and the recovery step for each, and lists what to capture before opening an issue.

### Common Issues

| Error | Cause | Resolution |
| :--- | :--- | :--- |
| `fatal: remote helper 'seafile' not found` | Helper binary not in `PATH` | Ensure `git-remote-seafile` or `git-remote-seafile.bat` is in a folder listed in your system `PATH`. |
| `DANGEROUS PATH COLLISION DETECTED (Trap 1)` | Local working tree is inside synced library at identical remote path | Change remote to an unsynced library (`seafile://code/repo`) or use an ignored subfolder (e.g. `seafile://Documents/seafile-git/repo`). |
| `UNIGNORED REMOTE PATH IN SYNCED LIBRARY (Trap 2)` | Remote destination in synced library is not in `seafile-ignore.txt` | Add the target subfolder (e.g. `seafile-git/`) to `seafile-ignore.txt` at the synced library root. |
| `Seafile library not found: 'XYZ'` | Library not yet created, name typo, or it is somebody else's and not shared with this account | Create the library in the Seafile Web UI or with `git-remote-seafile doctor <url> --create-library`, fix the spelling, or ask its owner to share it. The helper suggests close matches, and does not retry this error. |
| `git clone` of a repository with a 4 GiB+ file never finishes (Windows) | Git for Windows with `core.autocrlf=true` (its default) cannot check out a blob of 4 GiB or more: measured, a 5 GiB blob stalled a clone for 240 s+, and `git add` of such a file silently *truncates* it (5 GiB became 1 GiB) | `git clone -c core.autocrlf=false <url>`; for files this large set `core.autocrlf=false` *before* `git add`, or use the snapshot tool, which always stages byte-exact. The helper prints a warning when it sees such a pack. |
| `HTTP 401 Unauthorized` | Invalid or expired token | Run `git-remote-seafile login` to sign in again (or `check-auth` to see whether the credentials work and which server and account they belong to). |
| `Could not find Seafile credentials for '…'` | `SEAFILE_TOKEN` was set without `SEAFILE_SERVER`, so it was ignored | Set `SEAFILE_SERVER` alongside the token. A token is only sent to the server it names — see [SECURITY.md](SECURITY.md). |
| `Warning: the server refused an upload of … (HTTP 413)` (or `the connection was closed`) | A reverse proxy's request-size limit (nginx `client_max_body_size`) is smaller than the pack | Nothing to do: the push removes what it uploaded, rebuilds in smaller packs and goes on, up to six times. After a 413 it keeps four fifths of the size that worked as `remote.<name>.seafilegcmaxpackmib` in that repository and says so in a `Notice:`. `doctor <url> --upload-limit` measures the exact limit; if the push gives up, the limit is below 4 MiB and the proxy needs raising ([RUNBOOK.md](RUNBOOK.md) section 2). |
| `login`: `Error: http://… is plain HTTP` | `login` will not send a password unencrypted | Use the server's `https://` address. |
| `HTTP 403 Forbidden` on push | Read-only library permissions | Ensure your Seafile account has Read-Write permission on the target library. |
| `Failed to acquire lock: Failed to check dir /<folder>: HTTP 403 ... This account may not see here` (or `may not write here`, `Failed to create directory`) | The account has the library but not this folder: on Seafile Professional a folder permission (read-only, online preview or edit, invisible) applies to the folder and everything below it, and the lock is simply the first thing a push writes. | Push somewhere the account may write, or ask the library owner to change the folder permission (library settings -> Folder Permission). |
| `Failed to get download link for /<path>/HEAD: HTTP 403` (or `HTTP 500` with an HTML page) on the **first** push to a new path | Seafile Professional answers a file read under a folder that does not exist with 403 (one level missing) or a 500 page (two or more); Community Edition answers 404 (issue 6, measured on Pro 13.0.29). Later versions ask for the folder's listing and treat a missing folder as "not there yet". A 403 that remains means the account may not read that folder. | Upgrade. If the message still appears, check the library's and the folder's permissions, then run `git-remote-seafile doctor <url>` and add its output to the issue. Do not create `refs/heads/<branch>` by hand: a folder where a ref file belongs makes every run fail with `twice answered empty`. |
| `Push failed: Repository is locked by '<owner>' on '<machine>'` | Another client is mid-push and holds the lock | Wait for that push to finish, or raise `seafile.locktimeout`. If the other client crashed, the lease expires on its own (`seafile.locklease`, default 60s). `git-remote-seafile lock-status <url>` names the holder; `unlock <url> --force` breaks a stale lock. |
| `the uploaded packfile could not be verified on the remote (... bytes on the remote but ... locally); no ref was updated` | The push uploaded a pack and the directory listing does not show it whole (a truncated write, a proxy that answered 2xx for a failed upload) | Nothing was published; re-run the push. If it repeats, check the server and any proxy limits (`seafile.gcmaxpackmib`, §14 *Size and storage*). |
| `could not confirm lock ownership before updating this ref` | A long multi-ref push outlived its lease, or another client took the lock | The refs written so far are intact; re-run the push. Raise `seafile.locklease` for very slow links. |
| `error <ref> the ref may or may not have been updated: ...` | The update was sent, and the branch could not be read back to see whether the server accepted it | `git fetch` and look at the branch; push again if your commit is not on it. |
| `The server kept the other value of <ref> and stored this push's beside it as <name> (SFConflict ...)` | Someone else changed the branch while this push was on its way (it stalled, or the lock did not hold). Their value stays; the push says `fetch first` | `git fetch`, integrate, push again. Delete the named file in the web UI. |
| `error <ref> stale info` | `git push --force-with-lease` and the remote moved since you last fetched | `git fetch`, look at what landed, and push again. |
| `error <ref> the ref changed since this push listed it` (deleting a branch or tag) | Somebody pushed to it while your delete was waiting | `git fetch`, look at what was added, and delete it again if you still mean to. |
| `git push`, `pull` or `ls-remote` exits with status 128 and prints nothing (Git 2.34 to 2.36, for example Ubuntu 22.04) | v0.10.19 and earlier did not answer an option those Git versions send | Upgrade to v0.10.20. |
| `Warning: could not remove this run's lock file ...` | The push finished, but the server did not delete its lock ticket | Other pushes may wait until it expires. If none is running, `git-remote-seafile unlock --force <url>`. |
| `repair`: `there is no branch or tag at this URL, so nothing was checked` | The library or path is mistyped, or the repository is empty | Check the URL (`git remote -v`). |
| `... holds no HEAD, no refs and no packfiles, but this clone tracks branches from remote '<name>'` on a fetch or pull | The repository's folder was moved, renamed or deleted in the web UI, or the remote's URL points at an empty path | If it moved: `git remote set-url <name> <new url>`. If it was deleted on purpose: delete its tracking branches (`git branch -r -d <name>/<branch>`), or push to recreate it. Nothing was fetched and no branch was pruned. |
| `... holds no HEAD, no refs and no packfiles, but this clone fetched N ref(s) from remote '<name>' before` on a fetch | The same, for a clone that tracks nothing by configuration: a `git clone --bare` fetched with a refspec on the command line, or tags (`--prune-tags`). The helper remembers what each remote advertised (`<git-dir>/seafile-advertised/<remote>`, per URL) and refuses an empty advertisement for one that was not empty | If it moved: `git remote set-url <name> <new url>`. If it was deleted on purpose: delete `<git-dir>/seafile-advertised/<name>` (the message names the path). Nothing was fetched and nothing pruned. |
| `Warning: the ref <name> is listed but its content could not be read (missing or empty); it is not advertised` | A ref file the server lists could not be downloaded (a transient failure, or a damaged file) | Re-run. A branch that is missing from `git ls-remote` for this reason is *not* gone; do not run `gc` until it reads. `gc` refuses in this state. |
| `pack-<hash>.pack already on the remote; not uploaded again` (a `Note:` during a push) | The remote already holds a pack of that name at the size this push would send: an earlier push or another clone built the same object set. A name held at another size is not skipped, it is uploaded over | Nothing to do. The listing that verifies the push covers that pack too. |
| `the ref <name> is listed but its content could not be read, and this clone fetched it before` (a fetch stops) | A ref this clone has fetched is listed but its file is empty, missing, not an object id (a proxy's error page) or over 4 KiB. Advertising the rest would let `git fetch --prune` delete the branch here | Retry. If it stays, restore the ref's file on the server, or delete it there if the branch is meant to go. Nothing was fetched or pruned. |
| `<library>:<path> lists no branch, but this clone has fetched N from remote '<name>'` (a fetch stops) | `refs/heads` was moved, renamed or deleted on the server, or the account can no longer see it, while tags remain | Restore the folder. If every branch was deleted on purpose, delete the advertised-refs record the message names and the tracking branches, as it says. |
| `answered with Content-Encoding` (a download is refused) | A file host or proxy compressed a pack or object download; its length is then wrong | The client asks for `identity`; fix the proxy so it does not compress `/seafhttp/` responses. |
| `--x has no effect with --mode and will be refused from 0.11` (a `Warning:` before the run) | The mode never reads that option; it was always ignored | Drop the option; the run is the same without it |
| `restore destination is not a directory` (a restore stops) | `--into` names an existing file | Give a new or empty directory |
| `cannot expand ~name` / `has no parent to put a vault beside` (the snapshot tool stops) | A path with `~user` for a user the machine does not know, or a source that is a drive root with no `--vault` | Spell the path out; pass `--vault <directory>` |
| `push complete (the remote already has this snapshot)` | The push landed and only its answer was lost; the tool found its own commit on the remote and did not push again | Nothing: the snapshot is stored once |
| `error <ref> the remote lists this ref (or could not list its folder) but its content could not be read` | The ref file is listed (or its folder listing failed twice) but its download failed or came back empty, so the push cannot check what it would replace | Run `git-remote-seafile test <url>` and push again once the ref reads. A plain `git push --force` overwrites it anyway, if replacing it is what you want. |
| `Compaction refused: this account (...) is not the library's owner (...)` (or `--payload-delete`: `... snapshots under a hidden folder would look unreferenced`) | Seafile Professional, and the account is not the library's owner: a folder permission could hide refs or snapshots from it, and retention would delete what only those reach; gc refuses likewise | Run it as the library's owner. If no folder permission applies to this account, pass `--allow-non-owner` (gc) or `--payload-allow-non-owner` (`--payload-delete`). A report and the tail merge are not affected. |
| `... this library is owned by a group (...), so no account is its owner ...` | A Seafile Professional group (department) library: there is no owner account to run it as | Check that no folder permission applies to this account, then pass `--allow-non-owner` (gc) or `--payload-allow-non-owner` (`--payload-delete`). |
| `... the server did not say which edition it runs ...` | `/api2/server-info/` failed or gave no feature list (a proxy rule, an outage), so the tool cannot tell Community Edition from Professional | Retry; if it persists and the server is Community Edition, or no folder permission applies, pass `--allow-non-owner` / `--payload-allow-non-owner`. |
| `Note: ... This report may count live objects as unused` (from `--payload-gc` without `--payload-delete`) | The account is not the library's owner on Seafile Professional, so a folder permission may hide refs, and objects only those refs reach are printed as unused | Read the number as an upper bound; delete nothing from it, and run `--payload-gc` as the owner for a count to rely on. |
| `the lock ticket ... is listed but could not be read, so the queue cannot be trusted` | A ticket in `.git-lock.d/` cannot be downloaded or is empty, so the push cannot tell whether another client holds the lock | This blocks every push. If no push is running, run `git-remote-seafile unlock --force <url>` (it watches the queue for up to 600 s and deletes nothing if the ticket changes); or delete that file in the web UI. |
| `Warning: <ref> was written and read back, but the lock could not be proven afterwards` | The ref was written and verified; only the lock re-check after it failed (a transient read or write error) | Nothing to do unless another client pushed at the same moment: fetch and check. A lock that was *lost* is an error instead (`the lock was lost while this ref was being written`): fetch, check the remote, and push again. |
| `lfs-transfer`: `the server accepted the upload but lists <oid> ...` | The server or a proxy answered success for an LFS upload it did not store whole | Push again; if it repeats, check the proxy's request-size limit and the library's quota. |
| `Warning: <path> (1) appeared beside <path> as it was created ... it is left for you to delete in the web UI` | Two clients created the same folder at once (two first pushes to one new path); Seafile then makes a numbered copy. The helper removes such a copy only of its own folders (`.git-lock.d`, `refs`, `pack` ...), not of a folder you named | Nothing uses the copy. Delete it in the web UI when it is empty; the repository is the folder without the number. |
| `refusing to compact ...: git reads back N of M mirrored refs` / `... was listed by its parent directory but is now missing (404)` | `gc` could not prove it knows every ref, so it stopped before deleting anything | Nothing was deleted. Re-run once the listing is stable; it is the guard working. |
| `... is a folder on the server, and writing a file there would delete everything in it` | You pushed a branch or tag `a` while the remote holds `a/...` | Choose another name, or delete the branches under `a/` first. |
| `cannot create the folder ...: a file has that name` | You pushed `a/b` while the remote holds a branch or tag `a` | Choose another name, or delete `a` first. |
| `fatal: bad object <sha>` on clone or checkout | A ref names objects no remote packfile carries — a pack was removed out of band, or an upload was interrupted after the ref landed | From a clone that holds the objects (`git fsck --full` proves it): `git-remote-seafile repair <url> --dry-run` names the broken refs, and re-running without `--dry-run` uploads what they need. It never deletes and never rewrites a ref; the manual alternative is [RUNBOOK.md](RUNBOOK.md) §3.2. `repair` downloads every remote pack first and refuses, naming what it needs, when the temporary directory cannot hold about twice them (`--allow-low-disk` starts anyway). `repair --dry-run` only looks, and works with read-only access. |
| `the server returned a transfer link with an unreadable host` | A download or upload link had a backslash, userinfo or control character in its host | The helper will not send anything to it. Check the server's `SERVICE_URL` / `FILE_SERVER_ROOT` settings. |
| `N director(ies) could not be read, so what is under them is not in the snapshot` | The snapshot tool met a directory it cannot open (a permission, an ACL) | Make it readable, or `--exclude` it on purpose. |

### Known Limitations and What They Mean for You

The short list of what is supported and what is not guaranteed is [LIMITATIONS.md](LIMITATIONS.md).

These are the places where the tool, Git, or Seafile stops short. None is hidden: each is either reported at run time or listed here with what to do. "Measured" means observed on a real server (Seafile CE 13.0.28 or 13.0.29, and Pro 13.0.29 where a row says so) rather than inferred; see [DESIGN.md](DESIGN.md) §4.3.1 for the evidence.

#### Concurrency and consistency

| Limitation | What it means for you | What to do |
| :--- | :--- | :--- |
| **The lock is advisory.** Seafile enforces no lock, so the ticket lock reduces contention but cannot *force* exclusion on a client that ignores it. | Two helpers cooperate and never collide. A non-cooperating writer (an old version, a script, the web UI) can overwrite a ref. Measured: simultaneous same-path uploads all report success and leave `(SFConflict …)` copies beside the file. | The helper updates a ref only if it has not changed since the helper looked (the server's `update-api?head=`), re-reads it, and reports a push that lost as `fetch first`. It cannot protect against a writer that overwrites after it, and there is no such condition for deleting a branch. Recovery is in [RUNBOOK.md](RUNBOOK.md) §5. Keep all writers on the helper. |
| **Pushes are not atomic across refs.** `--atomic` is not supported; refs are written one at a time. | A push of several branches can land some and fail others; each ref is reported separately, exactly as git expects. | Re-run the push; completed refs are no-ops. |
| **A lost race is reported, not retried.** If another client moved the branch between the check and the write, you get `fetch first`. | Your push did not land; nothing is corrupted. | `git fetch`, integrate, push again. |
| **A merge holds the lock.** The automatic tail merge costs about 0.05 s per MiB and runs under the same lock, taken again right after the push has released it (a 4 GiB merge measured 3 min 43 s; if the lock cannot be had the merge is skipped and the next push retries). | Another person pushing during that window waits for it. | Keep `seafile.autogc` on for solo or small-team use; on a busy shared remote, set it to `false` and run `gc --tail` from a schedule. |
| **Each push is a burst of library commits.** Measured: about 13 history entries per push (ticket create/renew/delete, pack, index, ref). | The library's history view is noisy, and server history grows with every push. | Use a library dedicated to remotes, not your document library. |

#### Size and storage

| Limitation | What it means for you | What to do |
| :--- | :--- | :--- |
| **A single request has a ceiling on some servers.** Measured on the test server: 1.75 GiB accepted, 2 GiB reset. | An uncapped 4 GiB merged pack failed at the upload. | Handled: every pack is capped at `seafile.gcmaxpackmib` (1 GiB), and files of 1 GiB or more upload in `Content-Range` chunks (5 GiB verified byte-identical). If your proxy is stricter, lower `seafile.gcmaxpackmib`. |
| **LFS objects are never reclaimed.** No command compacts or expires `/lfs/`, and an object whose name and size match is not uploaded again. | A repository that churns large LFS files grows `/lfs/` for good; a damaged object of the right size is accepted until a checkout fails its hash. | Delete unreferenced objects by hand in the web UI; `git lfs fsck` after a clone. |
| **One object cannot be split.** A single blob larger than the cap becomes one larger pack. | It uploads in chunks and works, but it is not subject to the cap and a merge never moves it. | Nothing; it is frozen where it stands. |
| **Git for Windows cannot handle a 4 GiB+ blob with `core.autocrlf=true`** (its default). Measured: `git add` silently truncated a 5 GiB file to 1 GiB, and `git clone` of a real 5 GiB blob did not finish in 240 s. With `core.autocrlf=false` the same file added in 110 s and cloned in 11 s, byte-identical. | A very large raw-data file can be **silently corrupted at `git add`** before the helper ever sees it, and cannot be recovered from git afterwards. | Set `core.autocrlf=false` *before* adding such files (or mark them `-text` in `.gitattributes`), or use the snapshot tool, which always stages byte-exact. The helper warns when it sees a 4 GiB+ pack on Windows. |
| **Deleting history does not free server space immediately.** Removing a pack removes it from the library; the blocks are reclaimed only when the server's garbage collection runs after its retention window. | Compaction removes superseded packs and keeps every object; the server's disk follows when `seaf-gc` runs. | A server-administrator task. |
| **Tail merge never prunes.** It is a pure union of the small packs. | Objects from deleted branches survive, through a full `gc` too. | Run `git-remote-seafile gc <url>` occasionally for re-deltification; to shed objects, `gc --prune`. |
| **Merging and `gc` need scratch space.** Measured: scratch about 2x the data, memory about the data size while git maps the packs. | A large manual `gc` can fail late if the temp volume is small. | Point `TMPDIR` / `TEMP` at a volume with 2–3x the repository's packed size. |

#### Servers and libraries

| Limitation | What it means for you | What to do |
| :--- | :--- | :--- |
| **Encrypted libraries are refused.** | The helper stops with a clear message; the server serves their files only after a password the helper cannot supply. | Use an unencrypted library. For at-rest encryption, encrypt the volume or use a tool built for it. |
| **Validated against both editions of 13.0.** The real-server suite runs in CI against CE and Pro 13.0.29 containers and passed by hand before that (CE 13.0.28 before it): round trip, SHA-1 and SHA-256, concurrency, large files, Pro folder permissions. Clustered or object-store backends and releases before 13.0 are *expected* to work on the documented `/api2` surface but are not tested. | A problem on another deployment is not unexpected, just unreported. | Run `git-remote-seafile doctor <url>` first; report what it prints. |
| **Seafile's server-side file locking is not used.** It is Pro-only and its owner is the Seafile user, not the machine. | No change to behaviour. | None. |
| **On Pro, a folder permission inside a repository is not seen through.** A folder set *invisible* for an account is left out of that account's listing of its parent, and listing it answers 403 (measured on Pro 13.0.29). `gc` and `--payload-delete` decide what to keep from the refs they can list, so on Pro both refuse for an account that does not own the library (`--allow-non-owner`, `--payload-allow-non-owner` say no rule applies); the tail merge prunes nothing and is not affected. A fetch by such an account warns when a branch this clone tracks is missing from the listing, since `git fetch --prune` would delete it here. Deleting the last branch under a folder (`git push origin :refs/heads/team/topic`) normally removes the emptied folder too; for such an account it does not, because Pro's folder delete is recursive and measured to take a child the account cannot see (0.9.24 and earlier did remove it): the empty folder stays, a `Note:` says so, and until the owner removes it (or a branch is pushed there again) a fetch of the repository stops at that folder and names it, which is the loud failure the refs listing's guard exists for. | Run by an account that cannot see every ref, `gc` would repack without the hidden branches' commits, and retention would delete objects only a hidden snapshot names. | Put folder permissions on folders that hold whole repositories, never inside one, and run `gc` and `--payload-delete` as the library owner. |
| **The first push to an empty remote decides the object format.** With no refs there is nothing to infer SHA-256 from. | A SHA-256 repository works, but the format is only visible once a ref exists. | None; it is correct after the first push. |
| **A deleted or renamed library is noticed late.** The library id is cached for the process, so the failure appears at the point of use with the server's error. | A confusing 404 rather than "library not found". | Re-run; the cache is per process. |
| **Server time has one-second resolution.** The lock orders clients by the server's `Date`, never the local clock. | Two pushes inside the same second are ordered by tie-breaks, not by who was "first". | None; it is a fairness detail, not a correctness one. |

#### Git features

| Feature | Status |
| :--- | :--- |
| `--atomic`, push options (`-o`), signed pushes, `followtags` | Not supported; git refuses them before the push. |
| `--force-with-lease`, `--force-if-includes` | Supported. A push may rewrite history over exactly the value you last saw and is refused as `stale info` if the remote moved; the lock and the re-check under it still apply. `--force-if-includes` is checked by git itself (v0.10.20 and later; earlier versions refused the option). Before v0.10.20, a lease on a branch with non-ASCII characters did not work. |
| Shallow (`--depth`) or partial (`--filter`) clones | The helper installs every remote pack whatever git asked for, so these options do not reduce what is downloaded. It says so in a `Note:`. |
| `git lfs` | Supported through the custom transfer agent; `lfs.standalonetransferagent` is not scoped per remote, so a dual-remote setup splits objects (see §8.5 and §11.1). |
| Hostile repository config | `seafile.skipsafetychecks` and `seafile.gittimeout` are read only from system/global git config and the environment; a repository's own config cannot weaken them. |

#### Whole-tree snapshots (`git seafile-snapshot`)

| Limitation | What it means for you |
| :--- | :--- |
| Snapshot history is never pruned | Every snapshot is kept; pruning would rewrite history. Large files stored in payload mode can be removed with `--payload-gc --payload-keep`. |
| Secrets are permanent | `.env` and keys are captured by design and Git history is forever. Every run lists the credential-shaped paths; push only to a library only you can read. |
| File modes and symlinks on Windows | The executable bit is not reliably recorded; symlinks restore as text files unless `core.symlinks` is enabled. The snapshot tool's restore reports each such link in a `Warning:` and verifies everything else; any other mismatch stops it. |
| Embedded git repositories | The files are captured (ignored ones too); the nested `.git` (history, branches, stashes) is not, so back that up separately. `--no-embedded-repos` records only the commit id, as 0.9.0 did. |
| Timestamps and empty directories | Empty directories are not captured. File times are recorded since 0.9.2 (a run that pushes to a `seafile://` remote, or `--record-mtimes`) in `.seafile-payload/mtimes.json` and applied by a restore; touching a git-stored file without changing it makes no new snapshot, but a **payload** file's time is part of its manifest entry, so touching one does make a new snapshot (it uploads nothing; the snapshot id printed is unchanged because it digests path, size, mode and hash only). Older snapshots and `--no-record-mtimes` restore the checkout time. Directory times are not recorded. |
| Touching a file produces no commit | A heartbeat record of "a backup ran" is not available. |
| Case-insensitive filesystems and long Windows paths | `Foo.txt`/`foo.txt` may not both round-trip; a deep restore destination can exceed 260 characters. |
| Edits that leave no trace in the file's stats | On a filesystem with no change time of its own (FAT/exFAT, some volumes and shares), a same-size in-place rewrite with the old timestamp back defeats change detection; such files get a one-hour trust margin and the run says so. Measured on FAT32 and exFAT (SNAPSHOT.md section 5): Windows' drivers report no change time and round a modification time *up* to an even second, so a file written now can carry a time up to 2 s ahead (git then treats it as racy, and a same-size edit right after a snapshot is still caught); the Linux drivers renumber inodes on a remount or a trimmed cache, which makes every payload file be hashed again, and the run says that is why. On Windows, writes through a memory-mapped view (numpy `memmap`, SQLite/LMDB) leave *every* timestamp untouched on NTFS. `--payload-rehash` and `--rebuild-index` re-read the bytes; a writer like that should be `--exclude`d or stopped. |
| Paths behind a Windows junction | A junction (`mklink /J`, used by pnpm and some caches) is not followed: the paths behind it are **not captured**, and the run reports them. Move the target inside the tree or `--exclude` the junction. |
| Large payloads | The vault turns compression off and raises the big-file threshold after sampling, so a 20 GB tree stages at disk speed. A very large file that *changes* adds its own size to the remote per change until a merge; `seafile.autogc` bounds that. |
| Very large trees (measured) | A 1,000,000-file tree makes a ~156 MB manifest, parsed in ~6 s with a ~600 MB transient memory peak at restore. |

The full snapshot caveat list, with the reasoning, is in [SNAPSHOT.md](SNAPSHOT.md) §8.

---

## 15. Whole-Tree Snapshots (`git seafile-snapshot`)

This chapter has its own guide: **[SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md)**. A file your `.gitignore` excludes never enters a commit, so no remote helper can carry it (`.env`, a local database, build output); `git seafile-snapshot` captures the working tree as it lies on disk, ignored files and all, into byte-exact, versioned snapshots in a Seafile library. It ships in the same package and version as the helper. The first run needs one argument and later runs none:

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
