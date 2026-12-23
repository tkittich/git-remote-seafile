"""Pins: what keeps an object from garbage collection (STORE.md D6).

A pin is a **new write-once file** ``pins/<pin>/<random hex>.refs``, one reference a line, never rewritten: Seafile has no
atomic read-modify-write (two writers of one pin file left one reference, measured), so a pin is the union of every file in
its folder, conflict copies included.  ``unpin`` removes the folder.  A pin that cannot be read or is not valid **stops**
whoever reads it (``gc``), it never counts as "no pin".

A writer lists the object *after* its pin is readable (``Store.put(..., pin=)`` does), which is what lets ``gc`` (0.12) rename
an object away, re-read the pins, and put it back without a clock.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from ..client import SeafileAPIError
from . import refs
from .store import StoreError

if TYPE_CHECKING:
    from .store import Store

PINS = "pins"
#: A pin name is a plain file name (R7): it becomes a folder, so no separator, no dot-only name, no control character.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}")
MAX_PIN_FILE_BYTES = 8 * 1024 * 1024


def check_name(name: str) -> str:
    if name == "ls":
        raise StoreError("`ls` is not a pin name: `pin ls` lists the pins")
    if not _NAME.fullmatch(name) or name.endswith((" ", ".")):
        raise StoreError(f"{name!r} is not a pin name: use letters, digits, '.', '_', '-' or a space, starting with a letter "
                         "or digit, up to 64 characters")
    return name


def pin_folder(store: "Store", name: str) -> str:
    return f"{store.root}/{PINS}/{check_name(name)}"


def write(store: "Store", name: str, wanted: "list[refs.Ref]") -> str:
    """Write one pin file naming *wanted* and prove it is readable; returns the file's name."""
    folder = pin_folder(store, name)
    store.require_writable()
    full = sorted({str(r) for r in wanted})
    if not full:
        raise StoreError("nothing to pin")
    body = "".join(f"{r}\n" for r in full).encode("ascii")
    filename = f"{os.urandom(8).hex()}.refs"
    try:
        store.client.upload_file(store.repo_id, folder, filename, body, replace=False)
        back = store.client.get_file_bytes(store.repo_id, f"{folder}/{filename}", max_bytes=MAX_PIN_FILE_BYTES)
    except SeafileAPIError as exc:
        raise StoreError(f"could not write the pin {name!r}: {exc}") from None
    if back != body:
        raise StoreError(f"the pin {name!r} was written but could not be read back as written; run again")
    return filename


def files_of(store: "Store", name: str) -> "dict[str, list[refs.Ref]]":
    """Each file of one pin with the references it names, for a caller that must remove exactly what it has read."""
    inside = store._list_or_none(pin_folder(store, name), fresh=True)
    if inside is None:
        raise StoreError(f"could not confirm the contents of pin {name}")
    return files_listed(store, name, inside)


def files_listed(store: "Store", name: str, inside: list[dict[str, Any]]) -> dict[str, list[refs.Ref]]:
    """Read the exact files in a caller's listing, without replacing a proved listing by a new one."""
    return {str(e.get("name")): _read_pin_files(store, name, [e]) for e in inside if e.get("type") != "dir"}


def remove(store: "Store", name: str, only: "set[str] | None" = None) -> bool:
    """Remove a pin: each file in its folder **by its exact name**.  ``False`` when there was none (a pin another run removed is not an error).
    With *only*, just those files: one written since the caller read the pin stays.

    **The folder is left, empty.**  Deleting it, however recently it was listed as empty, takes a pin file that a concurrent ``pin`` wrote and read back in between
    .  An empty folder is no pin."""
    folder = pin_folder(store, name)
    store.require_writable(removes_old=True)
    present = [e for e in store._list(f"{store.root}/{PINS}") if e.get("name") == name]
    if not present:
        return False
    if present[0].get("type") != "dir":
        raise StoreError(f"{PINS}/{name} is not a pin folder; it is left alone")
    try:
        files = [e for e in store._list(folder) if e.get("type") != "dir" and (only is None or e.get("name") in only)]
        if not files:
            return False
        for entry in files:
            store.client.delete_entry(store.repo_id, f"{folder}/{entry.get('name')}")
    except SeafileAPIError as exc:
        raise StoreError(f"could not remove the pin {name!r}: {exc}") from None
    return True


def parse(text: str, where: str) -> "list[refs.Ref]":
    found: "list[refs.Ref]" = []
    # Split on line feeds only (U+2028 is not a line break here), and allow ``# ...`` comment lines: a later version may write
    # metadata (who pinned, until when) into a pin file and an older reader must not refuse it for that.
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            ref = refs.parse(line.strip())
        except refs.RefError as exc:
            raise StoreError(f"{where}, line {number}: {exc}") from None
        if not ref.is_full:
            raise StoreError(f"{where}, line {number}: a pin names full references, not {line.strip()!r}")
        found.append(ref)
    return found


def read_all(store: "Store", *, strict: bool = False) -> "dict[str, list[refs.Ref]]":
    """Every pin with the references it names.  A file that is listed but cannot be read or is not valid raises.

    With *strict* (what ``gc`` decides from): every listing carries a nonce, and a pin folder that the listing of ``pins/`` showed and
    that is **gone** a moment later raises instead of reading as an empty pin (``list_dir`` turns a 404 into ``[]``, so a vanished
    folder and an empty one looked alike; round 9, Opus P4).  A reader that only shows pins (``pin ls``) does not need to stop for it."""
    result: "dict[str, list[refs.Ref]]" = {}
    for folder in sorted(store._list(f"{store.root}/{PINS}", fresh=strict), key=lambda e: str(e.get("name", ""))):
        name = str(folder.get("name", ""))
        if folder.get("type") != "dir":
            continue          # not ours: reported by the caller as foreign, never read
        inside = store._list_or_none(f"{store.root}/{PINS}/{name}", fresh=strict)
        if inside is not None and not any(e.get("type") != "dir" for e in inside):
            continue                                            # an empty folder is what ``remove`` leaves: no pin
        if inside is None:
            if strict:
                raise StoreError(f"the pin folder {PINS}/{name} was listed and is gone: a pin was removed while this ran, "
                                 "and nothing is decided from a pin that vanished; run again")
            inside = []
        result[name] = _read_pin_files(store, name, inside)
    return result


def read_all_verified(store: "Store", witness: "str | None" = None) -> "dict[str, list[refs.Ref]]":
    """As ``read_all(strict=True)``, from listings proved fresh by the id chain (and, with *witness*, by the witness file): what
    ``gc --apply`` decides from.  Raises ``freshness.NotFresh`` when a listing cannot be proved (STORE.md D6, PROTOCOL.md section 10)."""
    from . import freshness

    root = freshness.fresh_root(store, witness)
    view = freshness.pins_view(store, root)
    return {name: _read_pin_files(store, name, list(listing.entries)) for name, listing in sorted(view.items())}


def _read_pin_files(store: "Store", name: str, inside: "list[dict[str, Any]]") -> "list[refs.Ref]":
    """The references of one pin: every file in its folder (conflict copies included), each read, size-checked and parsed."""
    wanted: "list[refs.Ref]" = []
    for entry in inside:
        if entry.get("type") == "dir":
            continue
        where = f"{PINS}/{name}/{entry.get('name')}"
        try:
            data = store.client.get_file_bytes(store.repo_id, f"{store.root}/{where}", max_bytes=MAX_PIN_FILE_BYTES)
        except SeafileAPIError as exc:
            raise StoreError(f"cannot read the pin file {where} ({exc}); nothing is decided from a pin that cannot be read") from None
        if data is None:
            raise StoreError(f"the pin file {where} is listed but cannot be read; nothing is decided from it")
        listed = entry.get("size")
        if isinstance(listed, int) and not isinstance(listed, bool) and listed != len(data):
            # A proxy that cut the body at a line end would give a valid pin with fewer references: fail-open for gc.
            raise StoreError(f"the pin file {where} read back at {len(data)} bytes, the listing says {listed}; "
                             "nothing is decided from it")
        try:
            found = parse(data.decode("utf-8"), where)
        except UnicodeDecodeError:
            raise StoreError(f"the pin file {where} is not text; nothing is decided from it") from None
        if not found:
            # ``write`` never writes an empty pin, so an empty body is a read that lost its bytes (a proxy, a
            # truncated reply): reading it as "pins nothing" would let a later gc delete what the pin keeps.
            raise StoreError(f"the pin file {where} is empty; nothing is decided from it")
        wanted.extend(found)
    return wanted
