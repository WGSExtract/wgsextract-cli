"""Shared My Genomes catalog bridge for the local HTTP server library.

Classic My Genomes (`wgsextract mygenomes`) and New UI Library (`/v1/library`)
share `<mygenomes_library>/<Entry>/genome-config.toml` as their single source
of truth so entries, renames, file assignments, removals, and visibility edits
carry over immediately when switching between views.
"""

from __future__ import annotations

import os
import stat
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import (
    CatalogFile,
    Entry,
    create_entry,
    path_key,
)
from wgsextract_cli.core.mygenomes.files import microarray_vendor
from wgsextract_cli.core.mygenomes.library import entries as mygenomes_entries
from wgsextract_cli.core.mygenomes.library import entry_files
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    choose_primary,
    remove_files,
    set_entry_metadata,
)
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import (
    _add_facts,
    _header_only,
    _id,
    _kind,
    _linked,
    _workspace,
    file_stamp,
)
from .library_browse import _apple_path, canonical_library_scope
from .operations import PathGuard, RequestError
from .transport import LibraryFile

if TYPE_CHECKING:
    from .library import LibraryScan
    from .library_registry import PersonEdit, Registry, ResolvedScan
    from .transport import LibraryPerson


def canonical_dir(path: Path) -> Path:
    """Canonical on-disk directory path matching ``canonical_library_scope``."""
    return canonical_library_scope(PathGuard([path])).roots[0]


def canonical_file(path: Path) -> tuple[Path, os.stat_result] | None:
    """Canonical non-symlink local regular file path and stat, or None."""
    raw = os.fspath(path)
    if "\0" in raw or is_network_path(raw) or not path.is_absolute():
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        return None
    if sys.platform == "darwin":
        try:
            fd = os.open(raw, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                finfo = os.fstat(fd)
                if not stat.S_ISREG(finfo.st_mode) or not os.path.samestat(info, finfo):
                    return None
                actual = _apple_path(fd)
                return actual, finfo
            finally:
                os.close(fd)
        except OSError:
            return None
    parent = canonical_dir(path.parent)
    resolved = parent / path.name
    try:
        check = resolved.lstat()
    except OSError:
        return None
    if (
        _linked(check)
        or not stat.S_ISREG(check.st_mode)
        or not os.path.samestat(info, check)
    ):
        return None
    return resolved, check


def check_entry_writable(entry: Entry) -> None:
    """Refuse linked, non-regular or online-only catalogs before writing."""
    for path in (entry.folder, entry.config_path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise RequestError(
                409,
                "conflict",
                f"Could not read {GENOME_CONFIG_NAME} in {entry.folder}: {error}",
            ) from error
        if _linked(info) or (
            path == entry.config_path and not stat.S_ISREG(info.st_mode)
        ):
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to write a My Genomes catalog through a symbolic link "
                "or non-regular file.",
            )
        if path == entry.config_path and is_cloud_offline(info):
            raise RequestError(
                409,
                "online_only",
                f"{GENOME_CONFIG_NAME} in {entry.folder} is online-only; make it "
                "available offline before updating it.",
            )
    if entry.config_online_only:
        raise RequestError(
            409,
            "online_only",
            f"{GENOME_CONFIG_NAME} in {entry.folder} is online-only; make it "
            "available offline before updating it.",
        )


def save_entry(entry: Entry) -> None:
    """Save ``entry`` after ``check_entry_writable``."""
    check_entry_writable(entry)
    try:
        entry.save()
    except UsageError as error:
        raise RequestError(409, "online_only", str(error)) from error
    except OSError as error:
        raise RequestError(
            500,
            "catalog_save_failed",
            f"Could not save {GENOME_CONFIG_NAME} in {entry.folder}: {error}",
        ) from error


def catalog_error(error: WGSExtractError) -> RequestError:
    """A fail-closed conflict when a My Genomes catalog can't be read or updated."""
    return RequestError(409, "conflict", f"My Genomes couldn't be updated: {error}")


_GENOME_ROLES = frozenset({"fastq", "alignment", "vcf", "microarray"})
_ALLOWED_CACHE_LOCK = threading.Lock()
_ALLOWED_CACHE: dict[Path, tuple[tuple[tuple[str, int, int], ...], frozenset[str]]] = {}


def _catalog_stamp(canon_root: Path) -> tuple[tuple[str, int, int], ...]:
    """Cheap mtime/size fingerprint of ``canon_root`` and its entry configs."""
    items: list[tuple[str, int, int]] = []
    try:
        root_stat = canon_root.stat()
    except OSError:
        return ()
    items.append(("", root_stat.st_mtime_ns, root_stat.st_size))
    pending: list[tuple[Path, int]] = [(canon_root, 1)]
    while pending:
        folder, depth = pending.pop()
        try:
            with os.scandir(folder) as listing:
                children = sorted(
                    (entry for entry in listing if entry.is_dir(follow_symlinks=False)),
                    key=lambda e: e.name,
                )
        except OSError:
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            child_path = Path(child.path)
            config = child_path / "genome-config.toml"
            try:
                cfg_stat = config.stat()
                items.append(
                    (
                        child_path.relative_to(canon_root).as_posix(),
                        cfg_stat.st_mtime_ns,
                        cfg_stat.st_size,
                    )
                )
            except OSError:
                if depth < 3:
                    pending.append((child_path, depth + 1))
    return tuple(items)


@dataclass
class CatalogSnapshot:
    root: Path
    entries_by_person: dict[str, Entry] = field(default_factory=dict)
    person_folders: dict[str, tuple[Path, Path]] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    relationships: dict[str, str] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    active_people: set[str] = field(default_factory=set)
    files: dict[str, tuple[LibraryFile, str]] = field(default_factory=dict)
    stamps: dict[str, tuple[int, ...]] = field(default_factory=dict)
    locations: dict[str, Path] = field(default_factory=dict)
    workspaces: dict[str, tuple[SampleWorkspace, WorkspaceState]] = field(
        default_factory=dict
    )
    hidden: set[str] = field(default_factory=set)
    folder_entries: list[
        tuple[Path, str, Entry, tuple[SampleWorkspace, WorkspaceState] | None]
    ] = field(default_factory=list)


def load_mygenomes_catalog(mygenomes_root: Path, guard: PathGuard) -> CatalogSnapshot:
    """Read My Genomes entries without mutating disk."""
    canon_root = canonical_dir(mygenomes_root)
    snapshot = CatalogSnapshot(root=canon_root)
    if not canon_root.is_dir():
        return snapshot
    for entry in mygenomes_entries(canon_root, include_removed=True):
        folder = canonical_dir(entry.folder)
        person_id = _id(folder)
        snapshot.entries_by_person[person_id] = entry
        snapshot.person_folders[person_id] = (folder, canon_root)
        snapshot.names[person_id] = entry.name
        if entry.note:
            snapshot.notes[person_id] = entry.note
        if entry.relationship:
            snapshot.relationships[person_id] = entry.relationship
        if entry.removed:
            snapshot.removed.add(person_id)
            continue
        snapshot.active_people.add(person_id)
        workspace = _workspace(folder, guard, read_facts=True)
        snapshot.folder_entries.append((folder, person_id, entry, workspace))
        resolved_files: list[tuple[CatalogFile, Path, os.stat_result, Any]] = []
        for catalog_entry in entry.files:
            if catalog_entry.role not in _GENOME_ROLES:
                continue
            resolved = canonical_file(catalog_entry.path)
            if resolved is None:
                continue
            canon_path, info = resolved
            online_only = is_cloud_offline(info)
            try:
                kind = _kind(canon_path, allow_read=not online_only)
                if (
                    kind is None
                    and not online_only
                    and catalog_entry.role == "microarray"
                    and microarray_vendor(canon_path) is not None
                ):
                    kind = "RAW"
                if kind is None or (
                    not online_only
                    and kind == "RAW"
                    and _header_only(canon_path, info.st_size)
                ):
                    continue
            except OSError:
                continue
            resolved_files.append((catalog_entry, canon_path, info, kind))
        external_parents = {
            canon_path.parent
            for _, canon_path, _, _ in resolved_files
            if not canon_path.is_relative_to(folder)
        }
        for catalog_entry, canon_path, info, kind in resolved_files:
            file_id = _id(canon_path)
            file = LibraryFile(
                id=file_id,
                name=canon_path.name,
                kind=kind,
                size_bytes=info.st_size,
                status="online_only" if is_cloud_offline(info) else "ready",
                origin=catalog_entry.origin,
            )
            if canon_path.is_relative_to(folder):
                if canon_path.parent != folder:
                    file["folder"] = canon_path.parent.relative_to(folder).as_posix()
            else:
                ancestors = [
                    parent
                    for parent in external_parents
                    if parent != canon_path.parent
                    and canon_path.parent.is_relative_to(parent)
                ]
                if ancestors:
                    top_dir = min(ancestors, key=lambda p: len(p.parts))
                    file["folder"] = canon_path.parent.relative_to(top_dir).as_posix()
                elif catalog_entry.origin == "generated":
                    file["folder"] = canon_path.parent.name
            if workspace is not None and file["status"] != "online_only":
                _add_facts(file, canon_path, *workspace)
                snapshot.workspaces[file_id] = workspace
            snapshot.files[file_id] = (file, person_id)
            snapshot.stamps[file_id] = file_stamp(info)
            snapshot.locations[file_id] = canon_path
            if catalog_entry.hidden:
                snapshot.hidden.add(file_id)
    return snapshot


_INDEX_SUFFIXES: dict[str, tuple[str, ...]] = {
    "BAM": (".bai", ".csi"),
    "CRAM": (".crai", ".csi"),
    "VCF": (".tbi", ".csi", ".idx"),
    "gVCF": (".tbi", ".csi", ".idx"),
}


def catalogued_allowed_paths(mygenomes_root: Path) -> frozenset[str]:
    """Exact local file paths (and adjacent index paths) catalogued in ``mygenomes_root``."""
    canon_root = canonical_dir(mygenomes_root)
    if not canon_root.is_dir():
        return frozenset()
    stamp = _catalog_stamp(canon_root)
    with _ALLOWED_CACHE_LOCK:
        cached = _ALLOWED_CACHE.get(canon_root)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    allowed: set[str] = set()
    for entry in mygenomes_entries(canon_root, include_removed=False):
        for catalog_entry in entry.files:
            if catalog_entry.hidden or catalog_entry.role not in _GENOME_ROLES:
                continue
            resolved = canonical_file(catalog_entry.path)
            if resolved is None:
                continue
            canon_path, info = resolved
            online_only = is_cloud_offline(info)
            try:
                kind = _kind(canon_path, allow_read=not online_only)
                if (
                    kind is None
                    and not online_only
                    and catalog_entry.role == "microarray"
                    and microarray_vendor(canon_path) is not None
                ):
                    kind = "RAW"
            except OSError:
                continue
            if kind is None:
                continue
            allowed.add(str(canon_path))
            raw_abs = os.path.normpath(os.path.abspath(str(catalog_entry.path)))
            allowed.add(raw_abs)
            for suffix in _INDEX_SUFFIXES.get(kind, ()):
                for candidate in (
                    Path(f"{canon_path}{suffix}"),
                    canon_path.with_suffix(suffix),
                ):
                    if candidate == canon_path:
                        continue
                    try:
                        cinfo = candidate.lstat()
                    except FileNotFoundError:
                        allowed.add(str(candidate))
                        continue
                    except OSError:
                        continue
                    if not _linked(cinfo) and stat.S_ISREG(cinfo.st_mode):
                        allowed.add(str(candidate))
    frozen = frozenset(allowed)
    with _ALLOWED_CACHE_LOCK:
        _ALLOWED_CACHE[canon_root] = (stamp, frozen)
    return frozen


def _find_entry_by_person_id(
    mygenomes_root: Path, person_id: str, *, include_removed: bool = True
) -> tuple[Entry, Path] | None:
    canon_root = canonical_dir(mygenomes_root)
    if not canon_root.is_dir():
        return None
    for entry in mygenomes_entries(canon_root, include_removed=include_removed):
        folder = canonical_dir(entry.folder)
        if _id(folder) == person_id:
            return entry, folder
    return None


def _catalogued_origin(entries: Iterable[Entry], path: Path) -> str | None:
    """The origin any catalog records for ``path``, failing closed to ``lab``."""
    found: str | None = None
    for other in entries:
        if (item := other.find(path)) is not None:
            if item.origin == "lab":
                return "lab"
            found = item.origin
    return found


def _remove_file_from_other_entries(
    known: Iterable[Entry], path: Path, *, keep_folder: Path
) -> None:
    keep_key = path_key(keep_folder)
    changed: list[Entry] = []
    for other in known:
        if path_key(other.folder) == keep_key:
            continue
        if other.find(path) is not None or path.absolute().is_relative_to(other.folder):
            check_entry_writable(other)
            if remove_files(other, [path]):
                changed.append(other)
    for other in changed:
        save_entry(other)


def register_in_mygenomes(
    mygenomes_root: Path,
    selection_path: Path,
    *,
    person_id: str | None,
    name: str,
    existing_files: Iterable[Path] = (),
    existing_note: str = "",
    existing_relationship: str = "",
) -> tuple[str, Entry]:
    """Persist a New UI file assignment directly into ``mygenomes_root``."""
    canon_root = canonical_dir(mygenomes_root)
    canon_root.mkdir(parents=True, exist_ok=True)
    known = mygenomes_entries(canon_root, include_removed=True)
    prior_origin = _catalogued_origin(known, selection_path)
    target: Entry | None = None
    target_folder: Path | None = None
    if person_id is not None:
        found = _find_entry_by_person_id(canon_root, person_id, include_removed=True)
        if found is not None:
            target, target_folder = found
            check_entry_writable(target)
            target.removed = False
    if target is None:
        target = create_entry(name, "genome", canon_root)
        target_folder = canonical_dir(target.folder)
        if existing_note:
            target.note = existing_note
        if existing_relationship:
            target.relationship = existing_relationship
        promoted: list[CatalogFile] = []
        for path in existing_files:
            if path_key(path) == path_key(selection_path):
                continue
            try:
                promoted.append(catalog_file(path, canon_root, user=False))
            except Exception:
                continue
        if promoted:
            add_files(target, promoted)
    assert target_folder is not None
    _remove_file_from_other_entries(known, selection_path, keep_folder=target_folder)
    cf = catalog_file(selection_path, canon_root, user=True)
    if prior_origin in ("lab", "generated"):
        # Keep catalog provenance: a lab original stays protected when moved.
        cf.origin = prior_origin  # type: ignore[assignment]
    add_files(target, [cf])
    save_entry(target)
    return _id(canonical_dir(target.folder)), target


def edit_person_in_mygenomes(
    mygenomes_root: Path, person_id: str, changes: PersonEdit
) -> bool:
    """Apply a person edit or removal directly to the matching ``genome-config.toml``."""
    found = _find_entry_by_person_id(mygenomes_root, person_id, include_removed=True)
    if found is None:
        return False
    target, _ = found
    if changes.get("removed"):
        try:
            children = list(target.folder.iterdir())
        except OSError:
            only_config = False
        else:
            # A catalog that still records files keeps their provenance.
            only_config = not target.files and all(
                child.name == target.config_path.name
                and not child.is_symlink()
                and child.is_file()
                for child in children
            )
        if only_config:
            target.config_path.unlink(missing_ok=True)
            try:
                target.folder.rmdir()
            except OSError:
                pass
        else:
            # Removed entries keep their [[files]] records so lab and generated
            # provenance still protects those files from output deletion.
            target.removed = True
            for key in list(target.primary):
                target.set_primary(key, None)
            save_entry(target)
        return True
    if "name" in changes:
        target.name = changes["name"]
    if "note" in changes:
        target.note = changes["note"]
    if "relationship" in changes:
        target.relationship = changes["relationship"]
    if "first_tested" in changes:
        set_entry_metadata(target, first_tested=changes["first_tested"])
    save_entry(target)
    return True


def create_person_in_mygenomes(mygenomes_root: Path, changes: PersonEdit) -> str:
    """Create an empty shared My Genomes entry for a New UI person."""
    canon_root = canonical_dir(mygenomes_root)
    canon_root.mkdir(parents=True, exist_ok=True)
    target = create_entry(changes["name"], "genome", canon_root)
    target.note = changes.get("note", "")
    target.relationship = changes.get("relationship", "")
    if first_tested := changes.get("first_tested"):
        set_entry_metadata(target, first_tested=first_tested)
    save_entry(target)
    return _id(canonical_dir(target.folder))


def add_catalog_person_folders(
    mygenomes_root: Path, scanned: LibraryScan, guard: PathGuard
) -> None:
    """Add active My Genomes entry folders to a scan's person folders."""
    catalog = load_mygenomes_catalog(mygenomes_root, guard)
    for person_id in catalog.active_people:
        scanned.person_folders.setdefault(person_id, catalog.person_folders[person_id])


def set_visibility_in_mygenomes(
    mygenomes_root: Path, paths: Iterable[Path], *, listed: bool
) -> set[str]:
    """Sync file unlists/restores with every My Genomes entry owning ``paths``.

    Every affected catalog is checked before any is written, so a linked or
    online-only catalog leaves all of them unchanged. Returns the path keys
    a catalog now records.
    """
    canon_root = canonical_dir(mygenomes_root)
    if not canon_root.is_dir():
        return set()
    wanted = list(paths)
    persisted: set[str] = set()
    changed: list[Entry] = []
    for target in mygenomes_entries(canon_root, include_removed=True):
        entry_changed = False
        for path in wanted:
            existing = target.find(path)
            inside = path.absolute().is_relative_to(target.folder)
            if existing is None and not inside:
                continue
            persisted.add(path_key(path))
            relative = (
                path.absolute().relative_to(target.folder).as_posix()
                if inside
                else None
            )
            if listed:
                if existing is not None and existing.hidden:
                    existing.hidden = False
                    entry_changed = True
                if relative is not None and relative in target.excluded:
                    target.excluded = [p for p in target.excluded if p != relative]
                    entry_changed = True
            else:
                if existing is not None and not existing.hidden:
                    existing.hidden = True
                    entry_changed = True
                if relative is not None and relative not in target.excluded:
                    target.excluded.append(relative)
                    entry_changed = True
                for key, chosen in list(target.primary.items()):
                    if path_key(chosen) == path_key(path):
                        target.set_primary(key, None)
                        entry_changed = True
        if entry_changed:
            choose_primary(target)
            changed.append(target)
    for target in changed:
        check_entry_writable(target)
    for target in changed:
        save_entry(target)
    return persisted


def sync_catalog_visibility(
    mygenomes_root: Path | None,
    file_ids: Iterable[str],
    listed: bool,
    scanned: ResolvedScan,
) -> set[str]:
    """Unlist or restore catalogued files in ``genome-config.toml``.

    Returns the file IDs a My Genomes catalog now records, and updates the
    snapshot's hidden set to match.
    """
    catalog = scanned.catalog
    paths = {fid: scanned.locations[fid] for fid in file_ids}
    if mygenomes_root is None or catalog is None or not paths:
        return set()
    try:
        persisted = set_visibility_in_mygenomes(
            mygenomes_root, paths.values(), listed=listed
        )
    except WGSExtractError as error:
        raise catalog_error(error) from error
    done = {fid for fid, path in paths.items() if path_key(path) in persisted}
    for fid in done:
        if listed:
            catalog.hidden.discard(fid)
        else:
            catalog.hidden.add(fid)
    return done


def migrate_registry_to_mygenomes(mygenomes_root: Path, registry: Registry) -> bool:
    """One-time migration of legacy ``library.json`` assignments/edits into ``mygenomes_root``."""
    if not registry.assignments and not registry.people:
        return False
    canon_root = canonical_dir(mygenomes_root)
    modified = False

    # First, migrate person edits for entries that already exist in mygenomes_root.
    if canon_root.is_dir():
        for person_id in list(registry.people):
            edit = registry.people[person_id]
            found = _find_entry_by_person_id(
                canon_root, person_id, include_removed=True
            )
            if found is None:
                continue
            target, _ = found
            if edit.get("removed"):
                if not target.removed:
                    edit_person_in_mygenomes(canon_root, person_id, edit)
            else:
                if "name" in edit:
                    target.name = edit["name"]
                if "note" in edit:
                    target.note = edit["note"]
                if "relationship" in edit:
                    target.relationship = edit["relationship"]
                save_entry(target)
            del registry.people[person_id]
            modified = True

    # Next, migrate explicit file assignments grouped by person.
    grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for file_id, assignment in list(registry.assignments.items()):
        location = assignment.get("location")
        if not isinstance(location, str) or not location:
            continue
        resolved = canonical_file(Path(location))
        if resolved is None:
            continue
        grouped.setdefault(assignment["person"], []).append(
            (file_id, {"assignment": assignment, "path": resolved[0]})
        )
    for person_id, items in grouped.items():
        edit = registry.people.get(person_id, {})
        if edit.get("removed"):
            for file_id, _ in items:
                registry.assignments.pop(file_id, None)
            registry.people.pop(person_id, None)
            modified = True
            continue
        name = edit.get("name") or items[0][1]["assignment"]["name"]
        note = edit.get("note", "")
        relationship = edit.get("relationship", "")
        target_person_id: str | None = person_id
        migrated_any = False
        for file_id, item in items:
            try:
                target_person_id, _ = register_in_mygenomes(
                    canon_root,
                    item["path"],
                    person_id=target_person_id,
                    name=name,
                    existing_note=note,
                    existing_relationship=relationship,
                )
            except Exception:
                continue
            registry.assignments.pop(file_id, None)
            migrated_any = True
            modified = True
        if migrated_any and person_id in registry.people:
            del registry.people[person_id]
            modified = True
    return modified


def overlay_mygenomes(
    mygenomes_root: Path,
    scanned: LibraryScan,
    registry: Registry,
    guard: PathGuard,
    names: dict[str, str],
    files: dict[str, tuple[LibraryFile, str | None]],
    stamps: dict[str, tuple[int, ...]],
    locations: dict[str, Path],
) -> CatalogSnapshot:
    """Layer My Genomes entries and catalogued files onto a filesystem scan."""
    catalog = load_mygenomes_catalog(mygenomes_root, guard)
    for folder, person_id, entry, workspace in catalog.folder_entries:
        for file_id in list(files):
            path = locations[file_id]
            if not path.is_relative_to(folder):
                continue
            if entry.is_excluded(path):
                if file_id not in catalog.files:
                    catalog.hidden.add(file_id)
                continue
            file_item, _ = files[file_id]
            files[file_id] = (file_item, person_id)
            if workspace is not None and file_id not in scanned.workspaces:
                scanned.workspaces[file_id] = workspace
    for person_id, name in catalog.names.items():
        names[person_id] = name
        scanned.person_folders[person_id] = catalog.person_folders[person_id]
    for file_id, (file_item, person_id) in catalog.files.items():
        files[file_id] = (file_item, person_id)
        stamps[file_id] = catalog.stamps[file_id]
        locations[file_id] = catalog.locations[file_id]
        if file_id in catalog.workspaces:
            scanned.workspaces[file_id] = catalog.workspaces[file_id]
    return catalog


def apply_mygenomes_edit(
    mygenomes_root: Path,
    person_id: str,
    changes: PersonEdit,
    registry: Registry,
    scanned: ResolvedScan,
    guard: PathGuard,
) -> bool:
    """Write a person edit/removal to ``genome-config.toml`` and update ``scanned``."""
    if not edit_person_in_mygenomes(mygenomes_root, person_id, changes):
        return False
    registry.people.pop(person_id, None)
    catalog = scanned.catalog
    if changes.get("removed"):
        for fid in [
            fid
            for fid, item in registry.assignments.items()
            if item["person"] == person_id
        ]:
            del registry.assignments[fid]
        if catalog is not None:
            catalog.active_people.discard(person_id)
            catalog.removed.add(person_id)
        for fid in [
            fid
            for fid, (_, pid) in scanned.files.items()
            if pid == person_id and not guard.allows_in_roots(scanned.locations[fid])
        ]:
            del scanned.files[fid]
            scanned.stamps.pop(fid, None)
            scanned.locations.pop(fid, None)
        return True
    if "name" in changes:
        scanned.names[person_id] = changes["name"]
    if catalog is not None:
        if "note" in changes:
            if changes["note"]:
                catalog.notes[person_id] = changes["note"]
            else:
                catalog.notes.pop(person_id, None)
        if "relationship" in changes:
            if changes["relationship"]:
                catalog.relationships[person_id] = changes["relationship"]
            else:
                catalog.relationships.pop(person_id, None)
    return True


def apply_mygenomes_registration(
    mygenomes_root: Path,
    selection_path: Path,
    file_id: str,
    old_person_id: str | None,
    name: str,
    existing_person: LibraryPerson | None,
    registry: Registry,
    scanned: ResolvedScan,
) -> tuple[str, str]:
    """Write a file registration to ``genome-config.toml`` and update ``scanned``."""
    existing_files = (
        [
            scanned.locations[item["id"]]
            for item in existing_person["files"]
            if item["id"] in scanned.locations
        ]
        if existing_person is not None
        else []
    )
    person_id, target = register_in_mygenomes(
        mygenomes_root,
        selection_path,
        person_id=old_person_id,
        name=name,
        existing_files=existing_files,
        existing_note=existing_person.get("note", "") if existing_person else "",
        existing_relationship=existing_person.get("relationship", "")
        if existing_person
        else "",
    )
    scanned.person_folders[person_id] = canonical_dir(target.folder)
    for alias in scanned.aliases.get(file_id, set()):
        registry.assignments.pop(alias, None)
    registry.assignments.pop(file_id, None)
    if file_id in scanned.files:
        reg_entry = target.find(selection_path)
        if reg_entry is not None:
            scanned.files[file_id][0]["origin"] = reg_entry.origin
    if old_person_id and old_person_id != person_id:
        for fid, (fitem, pid) in list(scanned.files.items()):
            if pid == old_person_id:
                loc = scanned.locations.get(fid)
                if loc is not None and (found := target.find(loc)) is not None:
                    fitem["origin"] = found.origin
                scanned.files[fid] = (fitem, person_id)
                registry.assignments.pop(fid, None)
        registry.people.pop(old_person_id, None)
    if scanned.catalog is not None:
        scanned.catalog.active_people.add(person_id)
        scanned.catalog.removed.discard(person_id)
        if target.note:
            scanned.catalog.notes[person_id] = target.note
        if target.relationship:
            scanned.catalog.relationships[person_id] = target.relationship
    return person_id, target.name


def _locate_mygenomes_file(
    mygenomes_root: Path, file_id: str
) -> tuple[Entry, Path, CatalogFile] | None:
    """Find the My Genomes entry and CatalogFile for ``file_id``."""
    canon_root = canonical_dir(mygenomes_root)
    if not canon_root.is_dir():
        return None
    for entry in mygenomes_entries(canon_root, include_removed=False):
        for view in entry_files(entry, include_hidden=True):
            resolved = canonical_file(view.file.path)
            if resolved is None:
                continue
            canon_path, _ = resolved
            if _id(canon_path) != file_id:
                continue
            existing = entry.find(view.file.path)
            if existing is None:
                existing = catalog_file(
                    canon_path,
                    canon_root,
                    role=view.file.role,
                    origin=view.file.origin,
                )
                entry.files.append(existing)
            return entry, canon_path, existing
    return None


def set_mygenomes_file_origin(mygenomes_root: Path, file_id: str, origin: str) -> bool:
    """Persist a file's ``lab`` / ``generated`` origin in ``genome-config.toml``."""
    if origin not in ("lab", "generated"):
        return False
    found = _locate_mygenomes_file(mygenomes_root, file_id)
    if found is None:
        return False
    entry, _canon_path, target = found
    target.origin = origin  # type: ignore[assignment]
    choose_primary(entry)
    save_entry(entry)
    return True


def move_mygenomes_file_person(
    mygenomes_root: Path,
    file_id: str,
    *,
    target_person_id: str | None = None,
    new_name: str | None = None,
) -> tuple[str, str] | None:
    """Move a catalogued file to another existing or newly created person."""
    found = _locate_mygenomes_file(mygenomes_root, file_id)
    if found is None:
        return None
    source, canon_path, item = found
    canon_root = canonical_dir(mygenomes_root)
    if target_person_id:
        located = _find_entry_by_person_id(
            canon_root, target_person_id, include_removed=False
        )
        if located is None:
            return None
        dest, dest_folder = located
    else:
        clean_name = (new_name or "").strip()
        if not clean_name:
            return None
        dest = create_entry(
            clean_name,
            "microarray" if item.role == "microarray" else "genome",
            canon_root,
        )
        dest_folder = canonical_dir(dest.folder)
    dest_person_id = _id(dest_folder)
    if path_key(source.folder) == path_key(dest.folder):
        return dest_person_id, dest.name
    moved = CatalogFile(
        path=canon_path,
        role=item.role,
        origin=item.origin,
        size=item.size,
        mtime=item.mtime,
        added=item.added,
        user=True,
        archive=item.archive,
        hidden=False,
        stats=dict(item.stats),
    )
    check_entry_writable(source)
    check_entry_writable(dest)
    add_files(dest, [moved])
    save_entry(dest)
    remove_files(source, [item.path])
    save_entry(source)
    return dest_person_id, dest.name
