"""``doctor`` for a repository in format 2: read-only checks of the log and of what it names (DESIGN_0.12_REDESIGN.md 3.8)."""

from __future__ import annotations

from .upgrade2 import UpgradeError, listed_size
from . import fence2, lists2, remote2, repolog
from .client import SeafileAPIError, SeafileClient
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


def store_here(client: SeafileClient, repo_id: str, repo_path: str) -> "str | None":
    """Why git must not write into *repo_path*: it is an ``sfblob`` store (a push there was accepted, and ``doctor`` suggested it)."""
    from .blob.store import MARKER

    if any(e.get("name") == MARKER for e in client.list_dir_checked(repo_id, repo_path or "/", fresh=True) or [] if isinstance(e, dict)):
        return f"{repo_path or '/'} is an sfblob store (it holds {MARKER}), so it takes no git repository: push to another folder"
    return None


def check(client: SeafileClient, repo_id: str, repo_path: str) -> "list[Finding] | None":
    """``[(level, text)]`` with level ``ok``, ``warn`` or ``FAIL``; ``None`` when the repository has no log (it is not in format 2)."""
    base = repo_path.rstrip("/")
    try:
        head = repolog.read_head(client, repo_id, base)
    except repolog.LogError as exc:
        return [Finding("FAIL", f"the log cannot be read: {exc}")]
    if head is None:
        later, _aside = repolog.signs_of_a_log(client, repo_id, base)
        if later:          # the same answer every command gives (round 12, P5-1)
            return [Finding("FAIL", repolog.LOG_IS_GONE.format(path=repo_path, sign=later))]
        return None
    out: list[Finding] = []
    state = head.state
    if problem := repolog.ambiguous_tail(head):
        return [Finding("FAIL", problem)]
    out.append(Finding("ok", f"the log is at entry {head.seq}: {len(state.refs)} branch(es) and tag(s), {len(state.packs)} packfile(s)"))
    if state.write <= repolog.WRITE_SUPPORTED:
        try:
            for what in fence2.put_back(client, repo_id, base):
                out.append(Finding("warn", f"{what}, which keeps older versions out, was missing and has been written again"))
        except SeafileAPIError as exc:
            out.append(Finding("warn", f"what keeps older versions out could not be checked or written back ({exc})"))
    try:
        files, total = _log_size(client, repo_id, base)
        out.append(Finding("ok", f"the log takes {total:,} bytes in {files:,} file(s); nothing removes old entries yet, so it grows with every push and cleanup"))
    except (SeafileAPIError, UpgradeError) as exc:          # an entry listed without a size is one the log cannot be measured by, not a crash
        out.append(Finding("warn", f"the size of the log could not be read ({exc})"))
    writers = repolog.recent_writers(client, repo_id, base)
    if writers:
        out.append(Finding("ok", f"written lately by: {shown(', '.join(writers))}"))
    sizes = {e["name"]: listed_size(e) for e in client.list_dir(repo_id, f"{base}/{remote2.PACK_FOLDER}", fresh=True) if isinstance(e, dict) and e.get("type") != "dir"}
    bad = [p.name for p in state.packs if sizes.get(p.name) != p.size]
    if bad:
        out.append(Finding("FAIL", f"{len(bad)} packfile(s) the log names are missing or the wrong size, for example {bad[0]}: run 'git-remote-seafile repair <url>'"))
    else:
        out.append(Finding("ok", "every packfile the log names is there at its size (sizes only; a clone checks the contents)"))
    unreadable = []
    listed: list[repolog.Listed | repolog.Retired] = [*state.retired, *state.indexes, *([state.seen] if state.seen else [])]
    for item in listed:
        try:
            lists2.read_list(client, repo_id, base, item.name, item.sha256)
        except Exception as exc:
            unreadable.append(f"{item.name} ({type(exc).__name__})")
    if unreadable:
        out.append(Finding("FAIL", f"{len(unreadable)} list file(s) cannot be read and hash-checked: {', '.join(unreadable[:3])}; gc forgets and sweeps nothing until they are, "
                            "and a damaged large-file index stops snapshots: run 'git-remote-seafile repair <url>'"))
    elif state.retired:
        out.append(Finding("ok", f"{len(state.retired)} retired list(s), all readable"))
    if state.broken:
        out.append(Finding("warn", f"{len(state.broken)} ref(s) are recorded as broken (missing objects or invalid branch targets): {', '.join(state.broken[:5])}", BROKEN_REFS))
    if state.lost:
        out.append(Finding("warn", f"{len(state.lost)} large file(s) are recorded as lost"))
    strays = fence2.strays(client, repo_id, base, state.taken_in)
    if strays:
        out.append(Finding("FAIL", f"an older version wrote into this repository ({', '.join(strays[:3])}): run 'git-remote-seafile upgrade <url>' to take it in", STRAYS))
    else:
        out.append(Finding("ok", "nothing an older version wrote is waiting to be taken in"))
    return out
