"""``doctor`` for a repository in format 2: read-only checks of the log and of what it names (DESIGN_0.12_REDESIGN.md 3.8)."""

from __future__ import annotations

from . import fence2, lists2, payload2, remote2, repolog
from .client_base import _LAYOUT_DIR_NAMES, STORE_FOLDERS, STORE_MARKER
from .client import ListedButUnreadableError, SeafileAPIError, SeafileClient
from .leftovers import files_left_in, large_files_of, leftover_folders, not_ours, packs_of
from .listing import entries_of, file_sizes, listed_size
from .report import shown


class Finding(tuple[str, str]):
    """``(level, text)`` and, for one a caller acts on, *about*: which it is.  The words are for a person and are reworded (``upgrade`` looked for some that ``doctor`` no longer said)."""

    about: str

    def __new__(cls, level: str, text: str, about: str = "") -> "Finding":
        made = super().__new__(cls, (level, text))
        made.about = about
        return made


#: ``Finding.about``: files of an older version wait to be taken in; refs recorded as broken
STRAYS, BROKEN_REFS = "strays", "broken refs"


def _log_size(client: SeafileClient, repo_id: str, base: str) -> "tuple[int, int]":
    """``(files, bytes)`` of the log: one listing for each thousand entries."""
    def listed(folder: str) -> "list[dict]":
        entries = client.list_dir_checked(repo_id, folder, fresh=True)
        if entries is None:          # a missing folder is not an empty one
            raise SeafileAPIError(f"there is no folder {folder}")
        return [e for e in entries if isinstance(e, dict)]

    files, total = 0, 0
    for shard in listed(f"{base}/log"):
        if shard.get("type") == "dir":
            for entry in listed(f"{base}/log/{shard['name']}"):
                if entry.get("type") != "dir":
                    files, total = files + 1, total + listed_size(entry)
    return files, total


def _late_large_files(client: SeafileClient, repo_id: str, base: str, retired: "set[str]", indexed: "set[str]") -> "tuple[int, int]":
    """``(files, bytes)`` in the old large-file folder that no retired list names and whose contents no index holds: a snapshot run of an older version stored them after the upgrade had copied the others.

    Only counted.  They look unused and may not be: the machine that sent them can hold the snapshot that needs them, not pushed yet, and nothing in the library says so."""
    if not any(e.get("name") == "payload" for e in entries_of(client, repo_id, base)) or not any(e.get("name") == "objects" for e in entries_of(client, repo_id, f"{base}/payload")):
        return 0, 0
    files, total = 0, 0
    for prefix in entries_of(client, repo_id, f"{base}/payload/objects"):
        if prefix.get("type") != "dir":
            continue
        for entry in entries_of(client, repo_id, f"{base}/payload/objects/{prefix['name']}"):
            if not payload2.OLD_OBJECT.match(entry["name"]) or entry["name"][:64] in indexed:          # what a killed upload left (``.part-``), or a copy the upgrade took over (its list may be set aside since)
                continue
            if entry.get("type") != "dir" and f"payload/objects/{prefix['name']}/{entry['name']}" not in retired:
                files, total = files + 1, total + listed_size(entry)
    return files, total


def _late_findings(client: SeafileClient, repo_id: str, base: str, retired: "set[str]", indexed: "set[str]") -> "list[Finding]":
    try:
        files, total = _late_large_files(client, repo_id, base, retired, indexed)
    except SeafileAPIError as exc:
        return [Finding("warn", f"the old large-file folder could not be looked at ({exc})")]
    if not files:
        return []
    return [Finding("warn", f"{files} large file(s) ({total:,} bytes) in payload/objects were stored by an older version after the upgrade had copied the others; the log does not list them and "
                    "nothing deletes them. They may belong to a snapshot that machine has not pushed: update it to 0.12 and run a snapshot there before you delete them")]


def store_here(client: SeafileClient, repo_id: str, repo_path: str) -> "str | None":
    """Why git must not write into *repo_path*: it is an ``sfblob`` store (a push there was accepted, and ``doctor`` suggested it)."""
    from .client_base import STORE_MARKER as MARKER

    if any(e.get("name") == MARKER for e in client.list_dir(repo_id, repo_path or "/", fresh=True) if isinstance(e, dict)):
        return f"{repo_path or '/'} is an sfblob store (it holds {MARKER}), so it takes no git repository: push to another folder"
    return None


def taken_here(client: SeafileClient, repo_id: str, repo_path: str) -> "str | None":
    """Why nothing is begun in *repo_path*, where no repository is: it is a store, or in a folder another repository keeps its own files in.  Asked before the first byte of a push, a snapshot
    and a large file.  One pushed into ``refs`` stopped every push to the outer one, and the ``upgrade`` that this advised named the inner one's files to be removed (W669); one in a store's own folder stopped all freeing there, and ``free`` empties ``staging`` (W767)."""
    parts = repo_path.strip("/").split("/")
    for at, name in enumerate(parts):
        above = "/" + "/".join(parts[:at])
        names = {str(e.get("name")) for e in entries_of(client, repo_id, above)}
        if (name in _LAYOUT_DIR_NAMES or name.startswith("refs.pre2-")) and ({"refs", "objects"} <= names or "log" in names and bool(names & {"objects", "lists2", "payload2", "grs-tmp"})):
            return f"{repo_path} is inside the repository at {above}, in the folder '{name}' that it keeps its own files in: use another folder"
        if name in STORE_FOLDERS and STORE_MARKER in names:
            return f"{repo_path} is inside the sfblob store at {above}, in the folder '{name}' that it keeps its own files in: use another folder"
    return store_here(client, repo_id, repo_path)


def _list_findings(unreadable: "dict[str, str]", untold: "dict[str, str]", state: repolog.State) -> "list[Finding]":
    """What is said of the list files the log names: damaged ones are repaired, and of one that could not be checked nothing is known."""
    out: "list[Finding]" = []
    if unreadable:
        out.append(Finding("FAIL", f"{len(unreadable)} list file(s) cannot be read and hash-checked: {', '.join(list(unreadable.values())[:3])}; gc forgets and sweeps nothing until they are, "
                            "and a damaged large-file index stops snapshots: run 'git-remote-seafile repair <url>'"))
    if untold:
        out.append(Finding("FAIL", f"{len(untold)} list file(s) could not be checked, so it is not known whether they are damaged: {next(iter(untold.values()))}"))
    if state.retired and not unreadable and not untold:
        out.append(Finding("ok", f"{len(state.retired)} retired list(s), all readable"))
    return out


def _leftovers(client: SeafileClient, repo_id: str, base: str) -> "list[Finding]":
    """What a stopped command left in the repository's temporary folder, or beside the pack folder: nothing names it, and until ``gc`` may take it, it takes space (W507)."""
    try:
        folders = leftover_folders(client, repo_id, base)
        found = list(folders)
        held = {folder: files_left_in(client, repo_id, folder) if is_folder else {} for folder, is_folder in folders.items()}
        inside = [why for folder in found if (why := fence2.another_inside(client, repo_id, folder)) is not None]
    except SeafileAPIError as exc:
        return [Finding("warn", f"what stopped commands left could not be looked for ({exc})")]
    if not found:
        return []
    if inside:          # "you may delete them" was said of a whole repository (W674)
        return [Finding("FAIL", why) for why in inside[:3]]
    packs = [folder for folder, files in held.items() if packs_of(files)]
    large = [folder for folder, files in held.items() if large_files_of(files)]
    other = [folder for folder, files in held.items() if not_ours(files)]
    said = []
    if packs:          # a pack folder that was restored from the trash beside a new one is numbered, and "you may delete them" was said of the only copy (W747)
        said.append(Finding("warn", f"{len(packs)} folder(s) that no log entry names hold packfiles: {', '.join(shown(f) for f in packs[:3])}. Do not delete them yet: they may be the only whole copy of what a branch needs. "
                            "When no command is running on any machine, run 'git-remote-seafile repair <url>', which looks through them; once it finds every branch whole, you may delete those packfiles"))
    if large:          # W749
        said.append(Finding("warn", f"{len(large)} folder(s) that no log entry names hold large files: {', '.join(shown(f) for f in large[:3])}. Do not delete them: one may be the last whole copy. "
                            f"'git-remote-seafile gc <url>' removes what a stopped command left in {payload2.TEMP_FOLDER} once it is old enough and nothing needs it; "
                            "after an index was lost it keeps what no index names"))
    if other:          # "objects (1)" may be a person's own folder (W750)
        said.append(Finding("warn", f"{len(other)} folder(s) that no log entry names hold files this tool did not make: {', '.join(shown(f) for f in other[:3])}. They may be somebody's own: look at them before you delete anything"))
    if rest := [folder for folder in found if folder not in packs + large + other]:
        said.append(Finding("warn", f"{len(rest)} folder(s) that no log entry names, left by a command that was stopped or is still running: {', '.join(shown(f) for f in rest[:3])}. "
                            "They only take space: when no command is running on any machine, you may delete them in the library's web interface"))
    return said


def _set_aside(client: SeafileClient, repo_id: str, base: str) -> "list[Finding]":
    try:
        return [Finding("warn", said) for said in repolog.entries_set_aside(client, repo_id, base)]
    except SeafileAPIError as exc:
        return [Finding("warn", f"log entries that were set aside could not be looked for ({exc})")]


def _log_size_findings(client: SeafileClient, repo_id: str, base: str) -> "list[Finding]":
    try:
        files, total = _log_size(client, repo_id, base)
        return [Finding("ok", f"the log takes {total:,} bytes in {files:,} file(s); nothing removes old entries yet, so it grows with every push and cleanup")]
    except SeafileAPIError as exc:          # an entry listed without a size is one the log cannot be measured by, not a crash
        return [Finding("warn", f"the size of the log could not be read ({exc})")]


def _stray_findings(client: SeafileClient, repo_id: str, base: str, taken_in: "tuple[str, ...]") -> "list[Finding]":
    strays = fence2.strays(client, repo_id, base, taken_in)
    if strays:
        return [Finding("FAIL", f"an older version wrote into this repository ({', '.join(strays[:3])}): run 'git-remote-seafile upgrade <url>' to take it in", STRAYS)]
    return [Finding("ok", "nothing an older version wrote is waiting to be taken in")]


def _large_file_findings(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> "list[Finding]":
    """Whether each large file the log lists is in its folder.  Asked only when every list could be read: a name that is gone says nothing of a file that another list may name again.  And
    asked of the newest entry: a snapshot that stores a file again adds a list and leaves the old one, so when the lists changed meanwhile, the new ones are judged."""
    try:
        for _try in range(repolog.SETTLE_TRIES):
            names = [name for item in state.indexes for name in payload2.names_judged(client, repo_id, base, item)]
            absent = {sha: name for sha, name in payload2.not_there(client, repo_id, base, names).items() if sha not in state.lost}
            later = repolog.read_head(client, repo_id, base) if absent else None
            if later is None or later.state.indexes == state.indexes:
                break
            state = later.state
        else:
            return [Finding("FAIL", "other machines kept storing large files while they were looked for: run 'git-remote-seafile doctor <url>' again")]
    except (SeafileAPIError, repolog.LogError) as exc:          # said as what it is, beside what else was found: never "gone", and never "all is there"
        return [Finding("FAIL", f"it could not be told whether the large files are there ({exc}): run 'git-remote-seafile doctor <url>' again")]
    if absent:
        name = next(iter(absent.values()))
        return [Finding("FAIL", f"{len(absent)} large file(s) that the log lists are not on the server (or have no bytes), for example {payload2.FOLDER}/{name[:2]}/{name}: "
                                "look for them in the library's trash or history, or run 'git seafile-snapshot' where the files still are: it stores again what the newest snapshot needs. "
                                "If they are gone for good, 'git seafile-snapshot payload gc' says what still needs them (it deletes nothing by itself)")]
    if names:
        return [Finding("ok", "every large file the log lists is there (names only; 'git seafile-snapshot payload verify all' reads those of the newest snapshot)")]
    return []


def _damaged_retired_entries(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> "list[Finding]":
    """Check that older log entries named by retired lists (used by ``gc`` for retention age) are readable."""
    out: "list[Finding]" = []
    for seq in sorted({item.since for item in state.retired}):
        try:
            repolog.entry_at(client, repo_id, base, seq)
        except (repolog.LogError, SeafileAPIError) as exc:
            out.append(Finding("FAIL", str(exc)))
            if len(out) >= 3:
                break
    return out


def check(client: SeafileClient, repo_id: str, repo_path: str) -> "list[Finding] | None":
    """``[(level, text)]`` with level ``ok``, ``warn`` or ``FAIL``; ``None`` when the repository has no log (it is not in format 2)."""
    base = repo_path.rstrip("/")
    try:
        head, later, _aside = repolog.head_or_signs(client, repo_id, base)
    except repolog.LogError as exc:
        return [Finding("FAIL", f"the log cannot be read: {exc}")]
    if head is None:
        if later:          # the same answer every command gives (round 12, P5-1)
            return [Finding("FAIL", repolog.LOG_IS_GONE.format(path=repo_path, sign=later))]
        return None
    out: list[Finding] = []
    if problem := repolog.ambiguous_tail(head):
        return [Finding("FAIL", problem)]
    unreadable: "dict[str, str]" = {}          # a list file judged damaged or gone, and one that nothing could be told about: only the first is repaired
    untold: "dict[str, str]" = {}
    retired: "set[str]" = set()          # what the retired lists of the entry judged here name
    indexed: "set[str]" = set()          # the hashes its large-file indexes hold

    def wrong_files(state: repolog.State) -> "set[str]":
        sizes = file_sizes(client.list_dir(repo_id, f"{base}/{remote2.PACK_FOLDER}", fresh=True))
        unreadable.clear()
        untold.clear()
        retired.clear()
        indexed.clear()
        listed: list[repolog.Listed | repolog.Retired] = [*state.retired, *state.indexes, *([state.seen] if state.seen else [])]
        for item in listed:
            try:
                names = payload2.names_judged(client, repo_id, base, item)
                if isinstance(item, repolog.Retired):
                    retired.update(names)
                elif isinstance(item, repolog.Listed) and item in state.indexes:
                    indexed.update(name[:64] for name in names)
            except lists2.DamagedList as exc:
                unreadable[item.name] = f"{item.name} ({type(exc).__name__})"
            except Exception as exc:          # noqa: BLE001 - a request that failed, or a later version's list: said as what it is, never as damage
                untold[item.name] = str(exc) if isinstance(exc, repolog.NewerFormat) else f"{exc}. Run 'git-remote-seafile doctor <url>' again." + (f" {lists2.EVERY_TIME}" if isinstance(exc, ListedButUnreadableError) else "")
        return {p.name for p in state.packs if sizes.get(p.name) != p.size} | set(unreadable) | set(untold)

    try:
        head, wrong = repolog.settled(client, repo_id, base, head, wrong_files)          # all of it is about one entry, and nothing another machine took out of use meanwhile is called damaged
    except repolog.LogError as exc:
        return [Finding("FAIL", f"the files the log names could not be judged: {exc}")]
    state = head.state
    out.append(Finding("ok", f"the log is at entry {head.seq}: {len(state.refs)} branch(es) and tag(s), {len(state.packs)} packfile(s)"))
    if state.write <= repolog.WRITE_SUPPORTED:
        try:
            for what in fence2.put_back(client, repo_id, base, state):
                out.append(Finding("warn", f"{what}, which keeps older versions out, was missing and has been written again"))
        except SeafileAPIError as exc:
            out.append(Finding("warn", f"what keeps older versions out could not be checked or written back ({exc})"))
    out += _log_size_findings(client, repo_id, base)
    out += _set_aside(client, repo_id, base)
    writers = repolog.recent_writers(client, repo_id, base)
    if writers:
        out.append(Finding("ok", f"written lately by: {shown(', '.join(writers))}"))
    bad = [p.name for p in state.packs if p.name in wrong]
    if bad:
        out.append(Finding("FAIL", f"{len(bad)} packfile(s) the log names are missing or the wrong size, for example {bad[0]}: restore a deleted one from the library's trash, and the earlier version of a damaged one from its history, "
                                   "or run 'git-remote-seafile repair <url>' in a clone that has the whole history"))
    else:
        out.append(Finding("ok", "every packfile the log names is there at its size (sizes only; a clone checks the contents)"))
    out += _list_findings(unreadable, untold, state)
    if state.retired and not (unreadable or untold):
        out += _damaged_retired_entries(client, repo_id, base, state)
    if state.broken:
        out.append(Finding("warn", f"{len(state.broken)} ref(s) are recorded as broken (missing objects or invalid branch targets): {', '.join(shown(r) for r in state.broken[:5])}", BROKEN_REFS))
    if state.lost:
        out.append(Finding("warn", f"{len(state.lost)} large file(s) are recorded as lost"))
    if not unreadable and not untold:          # an unreadable list says nothing about what it named
        out += _late_findings(client, repo_id, base, retired, indexed)
        out += _large_file_findings(client, repo_id, base, state)
    out += _leftovers(client, repo_id, base)
    out += _stray_findings(client, repo_id, base, state.taken_in)
    return out
