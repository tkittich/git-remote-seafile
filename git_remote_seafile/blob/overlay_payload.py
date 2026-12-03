"""``sfblob migrate --from-payload-vault``: a git vault's payload files become names in an overlay store (PLAN_0.12 D1; round 27: the read-only bridge, folded into 0.12).

A payload object is ``<vault>/payload/objects/<sha256[:2]>/<sha256>`` and its bytes are exactly the file's; an overlay object is ``<store>/blobs/<sha256[:2]>/<sha256>``.  So the bytes
need not move through this machine: each missing object is **copied on the server** (one library; the copy shares blocks, but the account's quota counts it in full, which is said before
it starts), its size is checked by a fresh listing, and one layer, complete for ``payload/<name>/``, names every file of the snapshot under its manifest path.  The vault is never changed:
nothing is moved, nothing is deleted (a backup that becomes a store stops being a backup), and a snapshot's payload that the vault's own ``payload gc`` pruned is reported as gone, not named.
Run again (or with a newer snapshot) it copies only what is missing and the layer replaces the folder's earlier names; a file the snapshot keeps in git, not in the payload, is not here.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any

from . import names, overlay_migrate, overlay_put, record
from .store import Store, StoreError

BATCH = 50                                                 # object names in one server-side copy request


@dataclass
class ImportPlan:
    layer: overlay_migrate.Layer
    to_copy: "dict[str, list[str]]" = field(default_factory=dict)       # fan-out folder -> the object names to copy there
    sizes: "dict[str, int]" = field(default_factory=dict)               # hash -> the size the manifest says
    gone: "list[tuple[str, str]]" = field(default_factory=list)         # (path, hash) of a manifest file whose object the vault no longer holds
    wrong_size: "list[tuple[str, str]]" = field(default_factory=list)   # (path, hash): the vault's object is not the size the manifest says
    notes: "list[str]" = field(default_factory=list)

    @property
    def copy_count(self) -> int:
        return sum(len(v) for v in self.to_copy.values())

    @property
    def copy_bytes(self) -> int:
        return sum(self.sizes[h] for names in self.to_copy.values() for h in names)


def _listing(store: Store, path: str) -> "dict[str, int]":
    out: "dict[str, int]" = {}
    for e in store.client.list_dir_checked(store.repo_id, path, fresh=True) or []:
        if e.get("type") != "dir":
            out[str(e.get("name"))] = int(e.get("size") or 0)
    return out


def make_plan(store: Store, vault: Store, st: Any, entries: "list[record.Entry]", name: str, times: "dict[str, tuple[int, bool]] | None" = None) -> ImportPlan:
    """What would be copied and named.  The vault's sizes come from fresh listings of the fan-out folders the snapshot uses; the store's from its whole ``blobs/`` listing."""
    if vault.repo_id != store.repo_id:
        raise StoreError("the vault and the store are in different libraries: a server-side copy works inside one library. Put the store in the vault's library, "
                         "or restore the vault's files with `git seafile-snapshot restore` and `sfblob put` the folder")
    try:
        names.check_storable(name)
    except names.NamesError as exc:
        raise StoreError(f"--name {name!r} is not a folder name ({exc}): nothing was copied") from None
    bad = []
    fixed: "list[record.Entry]" = []
    for e in entries:                                                   # every name is checked (and made NFC, as the store writes it) BEFORE a byte is copied: a copy is quota (round 28, Gemini 3.2, 3.3)
        path = unicodedata.normalize("NFC", e.path)
        try:
            for comp in path.split("/"):
                names.check_storable(comp)
        except names.NamesError:
            bad.append(e.path)
            continue
        fixed.append(record.Entry(path, e.size, e.ref))
    if bad:
        raise StoreError(f"the snapshot holds {len(bad)} name(s) the store cannot hold (for example {bad[0]!r}): nothing was copied")
    entries = fixed
    said = {unicodedata.normalize("NFC", path): value for path, value in (times or {}).items()}
    folder = f"payload/{name}"
    try:                                                                # the same rules as the layer write, BEFORE a copy: two paths that are one name once in NFC (round 34, Gemini D12), a file and a folder of one name
        overlay_put.tree_of([(overlay_put.FileSpec(f"{folder}/{e.path}", None, 0), e.ref.hex, e.size) for e in entries], [folder])
    except StoreError as exc:
        raise StoreError(f"the snapshot holds names the store cannot hold together ({exc}): nothing was copied; restore it with `git seafile-snapshot restore`, rename, and `sfblob put` the folder") from None
    plan = ImportPlan(overlay_migrate.Layer(folder))
    by_dir: "dict[str, list[record.Entry]]" = {}
    for e in entries:
        by_dir.setdefault(e.ref.hex[:2], []).append(e)
    present: "dict[str, int]" = {}
    for xx in sorted(by_dir):                                           # only the fan-out folders the snapshot uses (a whole-store scan was 269 requests for a one-file dry run)
        present.update(_listing(store, f"{store.root}/blobs/{xx}"))
    vault_has: "dict[str, int]" = {}
    for xx in sorted(by_dir):
        vault_has.update(_listing(vault, f"{vault.root}/payload/objects/{xx}"))
    wanted: "dict[str, int]" = {}
    for e in entries:
        h = e.ref.hex
        if h in present and present[h] != e.size:
            plan.wrong_size.append((e.path, h))
            continue
        if h not in present:
            if h not in vault_has:
                plan.gone.append((e.path, h))
                continue
            if vault_has[h] != e.size:
                plan.wrong_size.append((e.path, h))
                continue
            wanted[h] = e.size
        plan.layer.files[f"{folder}/{e.path}"] = (h, e.size)
        plan.sizes[h] = e.size
        if e.path in said:
            plan.layer.meta[f"{folder}/{e.path}"] = said[e.path]
    for h in wanted:
        plan.to_copy.setdefault(h[:2], []).append(h)
    view = st.view_entries()
    have = {p: v for p, v in view.items() if p.startswith(folder + "/")}
    meta = plan.layer.meta
    plan.layer.already = set(have) == set(plan.layer.files) and all(
        v[0] == plan.layer.files[p][0] and (p not in meta or (v[2], v[3]) == meta[p]) for p, v in have.items())          # names an earlier build gave without times are named again
    return plan


def copy_objects(store: Store, vault: Store, plan: ImportPlan) -> "list[str]":
    """Copy every object ``plan`` needs, server-side, then check each by a fresh listing: its name is there at the manifest's size.  Returns what is not (the layer must not name it)."""
    client = store.client
    failed: "list[str]" = []
    for xx, hashes in sorted(plan.to_copy.items()):
        client.mkdir_p(store.repo_id, f"{store.root}/blobs/{xx}")
        for i in range(0, len(hashes), BATCH):
            client.copy_entries(store.repo_id, f"{vault.root}/payload/objects/{xx}", hashes[i:i + BATCH], f"{store.root}/blobs/{xx}")
        landed = _listing(store, f"{store.root}/blobs/{xx}")
        failed += [h for h in hashes if landed.get(h) != plan.sizes[h]]
    return failed
