"""Writes from the New UI Library into the shared My Genomes catalogs.

File registrations, person edits and removals, visibility, origin and
person moves all land in ``<mygenomes_library>/<Entry>/genome-config.toml``;
each write checks the catalogs it touches first and fails closed.
"""

from __future__ import annotations

import stat
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME, GenomeConfigChanged
from wgsextract_cli.core.mygenomes.catalog import (
    CatalogFile,
    Entry,
    create_entry,
    path_key,
)
from wgsextract_cli.core.mygenomes.files import Origin, generated_origin
from wgsextract_cli.core.mygenomes.library import LibraryOrigins, entry_files
from wgsextract_cli.core.mygenomes.library import entries as mygenomes_entries
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    choose_primary,
    remove_files,
    set_entry_metadata,
)
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _id, _linked
from .library_catalog_sync import effective_origin
from .library_mygenomes import (
    anchored_mygenomes_dir,
    canonical_dir,
    canonical_file,
    ensure_anchored_mygenomes_dir,
)
from .operations import PathGuard, RequestError

if TYPE_CHECKING:
    from .library_registry import Assignment, PersonEdit, Registry, ResolvedScan
    from .transport import LibraryPerson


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
    """Save ``entry`` after ``check_entry_writable``. A catalog holding
    tables it can't represent is refused, since saving would drop them."""
    check_entry_writable(entry)
    try:
        entry.require_readable_catalog("updating it")
        entry.save()
    except GenomeConfigChanged as error:
        raise RequestError(409, "library_changed", str(error)) from error
    except UsageError as error:
        raise RequestError(409, "online_only", str(error)) from error
    except WGSExtractError as error:
        raise catalog_error(error) from error
    except OSError as error:
        raise RequestError(
            500,
            "catalog_save_failed",
            f"Could not save {GENOME_CONFIG_NAME} in {entry.folder}: {error}",
        ) from error


def catalog_error(error: WGSExtractError) -> RequestError:
    """A fail-closed conflict when a My Genomes catalog can't be read or updated."""
    return RequestError(409, "conflict", f"My Genomes couldn't be updated: {error}")


def _find_entry_by_person_id(
    mygenomes_root: Path, person_id: str, *, include_removed: bool = True
) -> tuple[Entry, Path] | None:
    canon_root = anchored_mygenomes_dir(
        mygenomes_root, allow_missing=True, for_write=True
    )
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


def _registration_origin(
    entries: Iterable[Entry], path: Path, current: Origin | None
) -> Origin:
    """The origin to record when cataloguing ``path`` for a person.

    An explicit catalog record and the file's current effective origin both
    count, and ``lab`` from either wins. With neither, the effective rules of
    the known entries decide (``LibraryOrigins``), then the file's own path;
    being inside the My Genomes library alone never makes a file generated.
    """
    known = list(entries)
    catalogued = _catalogued_origin(known, path)
    if "lab" in (catalogued, current):
        return "lab"
    if catalogued == "generated" or current == "generated":
        return "generated"
    if (recorded := LibraryOrigins.of(known).origin(path)) is not None:
        return recorded
    return "generated" if generated_origin(path.absolute()) else "lab"


def _release_from_other_entries(
    known: Iterable[Entry], paths: list[Path], *, keep_folder: Path | None
) -> list[Entry]:
    """Take ``paths`` out of every entry but ``keep_folder``'s, in memory only.

    Every such catalog is checked writable before any is changed. Returns
    the changed entries, which the caller saves after the files' new owner
    so a failed save never leaves a file without a record.
    """
    keep_key = path_key(keep_folder) if keep_folder is not None else None
    owners: list[tuple[Entry, list[Path]]] = []
    for other in known:
        if path_key(other.folder) == keep_key:
            continue
        owned = [
            path
            for path in paths
            if other.find(path) is not None
            or path.absolute().is_relative_to(other.folder)
        ]
        if owned:
            check_entry_writable(other)
            owners.append((other, owned))
    return [other for other, owned in owners if remove_files(other, owned)]


def register_in_mygenomes(
    mygenomes_root: Path,
    selection_path: Path,
    *,
    person_id: str | None,
    name: str,
    current_origin: Origin | None = None,
    existing_files: Iterable[tuple[Path, Origin | None]] = (),
    existing_note: str = "",
    existing_relationship: str = "",
) -> tuple[str, Entry]:
    """Persist a New UI file assignment directly into ``mygenomes_root``.

    ``current_origin`` and each existing file's origin are the files' current
    effective origins; the recorded origin never downgrades one that is lab.
    """
    canon_root = ensure_anchored_mygenomes_dir(mygenomes_root)
    known = mygenomes_entries(canon_root, include_removed=True)
    origin = _registration_origin(known, selection_path, current_origin)
    cf = catalog_file(selection_path, canon_root, origin=origin, user=True)
    return _register_catalog_files(
        canon_root,
        known,
        [cf],
        person_id=person_id,
        name=name,
        existing_files=existing_files,
        existing_note=existing_note,
        existing_relationship=existing_relationship,
    )


def _register_catalog_files(
    canon_root: Path,
    known: list[Entry],
    files: list[CatalogFile],
    *,
    person_id: str | None,
    name: str,
    existing_files: Iterable[tuple[Path, Origin | None]] = (),
    existing_note: str = "",
    existing_relationship: str = "",
    legacy_edit: PersonEdit | None = None,
) -> tuple[str, Entry]:
    target: Entry | None = None
    target_folder: Path | None = None
    if person_id is not None:
        found = _find_entry_by_person_id(canon_root, person_id, include_removed=True)
        if found is not None:
            target, target_folder = found
            check_entry_writable(target)
            target.removed = False
    # Every catalog is checked before a new entry folder is made.
    paths = [file.path for file in files]
    released = _release_from_other_entries(known, paths, keep_folder=target_folder)
    if target is None:
        target = create_entry(name, "genome", canon_root)
        if existing_note:
            target.note = existing_note
        if existing_relationship:
            target.relationship = existing_relationship
        promoted: list[CatalogFile] = []
        selected = {path_key(path) for path in paths}
        for path, path_origin in existing_files:
            if path_key(path) in selected:
                continue
            try:
                promoted.append(
                    catalog_file(
                        path,
                        canon_root,
                        origin=_registration_origin(known, path, path_origin),
                    )
                )
            except Exception:
                continue
        if promoted:
            add_files(target, promoted)
    if legacy_edit:
        _apply_person_metadata(target, legacy_edit)
    # Preserve primary selection in registration order, even though we save once.
    for file in files:
        add_files(target, [file])
    save_entry(target)
    for other in released:
        save_entry(other)
    return _id(canonical_dir(target.folder)), target


def _apply_person_metadata(target: Entry, changes: PersonEdit) -> None:
    if "name" in changes:
        target.name = changes["name"]
    if "note" in changes:
        target.note = changes["note"]
    if "relationship" in changes:
        target.relationship = changes["relationship"]


def edit_person_in_mygenomes(
    mygenomes_root: Path, person_id: str, changes: PersonEdit
) -> bool:
    """Apply a person edit or removal directly to the matching ``genome-config.toml``."""
    found = _find_entry_by_person_id(mygenomes_root, person_id, include_removed=True)
    if found is None:
        return False
    target, _ = found
    if changes.get("removed"):
        # An online-only, linked or unreadable catalog may record files this
        # removal can't see; refuse before deciding the catalog is empty.
        check_entry_writable(target)
        try:
            target.require_readable_catalog("removing this person")
        except WGSExtractError as error:
            raise catalog_error(error) from error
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
    _apply_person_metadata(target, changes)
    if "first_tested" in changes:
        set_entry_metadata(target, first_tested=changes["first_tested"])
    save_entry(target)
    return True


def create_person_in_mygenomes(mygenomes_root: Path, changes: PersonEdit) -> str:
    """Create an empty shared My Genomes entry for a New UI person."""
    canon_root = ensure_anchored_mygenomes_dir(mygenomes_root)
    target = create_entry(changes["name"], "genome", canon_root)
    target.note = changes.get("note", "")
    target.relationship = changes.get("relationship", "")
    if first_tested := changes.get("first_tested"):
        set_entry_metadata(target, first_tested=first_tested)
    save_entry(target)
    return _id(canonical_dir(target.folder))


def set_visibility_in_mygenomes(
    mygenomes_root: Path, paths: Iterable[Path], *, listed: bool
) -> set[str]:
    """Sync file unlists/restores with every My Genomes entry owning ``paths``.

    Every affected catalog is checked before any is written, so a linked or
    online-only catalog leaves all of them unchanged. Returns the path keys
    a catalog now records.
    """
    canon_root = anchored_mygenomes_dir(
        mygenomes_root, allow_missing=True, for_write=True
    )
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


@without_dataless_materialization()
def migrate_registry_to_mygenomes(mygenomes_root: Path, registry: Registry) -> bool:
    """One-time migration of legacy ``library.json`` assignments/edits into ``mygenomes_root``."""
    if not registry.assignments and not registry.people:
        return False
    canon_root = anchored_mygenomes_dir(
        mygenomes_root, allow_missing=True, for_write=True
    )
    modified = False

    grouped: dict[str, list[tuple[str, Assignment, Path]]] = {}
    deferred: set[str] = set()
    for file_id, assignment in registry.assignments.items():
        location = assignment.get("location")
        if not isinstance(location, str) or not location:
            continue
        person_id = assignment["person"]
        try:
            resolved = canonical_file(Path(location), refuse_dataless=True)
        except OnlineOnlyError:
            deferred.add(person_id)
            continue
        if resolved is not None:
            grouped.setdefault(person_id, []).append((file_id, assignment, resolved[0]))

    # Edits for people with assignments are saved with the prepared files.
    for person_id, edit in list(registry.people.items()):
        if person_id in deferred or (person_id in grouped and not edit.get("removed")):
            continue
        found = _find_entry_by_person_id(canon_root, person_id)
        if found is None:
            continue
        target, _ = found
        if edit.get("removed"):
            if not target.removed:
                edit_person_in_mygenomes(canon_root, person_id, edit)
        else:
            _apply_person_metadata(target, edit)
            save_entry(target)
        del registry.people[person_id]
        modified = True

    for person_id, items in grouped.items():
        if person_id in deferred:
            continue
        edit = registry.people.get(person_id, {})
        if not edit.get("removed"):
            try:
                known = mygenomes_entries(canon_root, include_removed=True)
                # Prepare all files before writing anything for this person. A
                # dataless refusal must leave their assignments and edit together.
                files = [
                    catalog_file(
                        path,
                        canon_root,
                        origin=_registration_origin(
                            known, path, registry.origins.get(file_id)
                        ),
                        user=True,
                    )
                    for file_id, _, path in items
                ]
                _register_catalog_files(
                    canon_root,
                    known,
                    files,
                    person_id=person_id,
                    name=edit.get("name") or items[0][1]["name"],
                    legacy_edit=edit,
                )
            except Exception:
                continue
        for file_id, _, _ in items:
            del registry.assignments[file_id]
        registry.people.pop(person_id, None)
        modified = True
    return modified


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


def current_file_origin(
    file_id: str, path: Path, registry: Registry, scanned: ResolvedScan
) -> Origin:
    """A file's current effective origin, where any lab mark wins."""
    record = scanned.files.get(file_id)
    if record is not None and record[0].get("origin") == "lab":
        return "lab"
    return effective_origin(file_id, path, registry.origins, scanned.all_overlays())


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
            (
                scanned.locations[item["id"]],
                current_file_origin(
                    item["id"], scanned.locations[item["id"]], registry, scanned
                ),
            )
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
        current_origin=current_file_origin(file_id, selection_path, registry, scanned),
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
    canon_root = anchored_mygenomes_dir(
        mygenomes_root, allow_missing=True, for_write=True
    )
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
    canon_root = anchored_mygenomes_dir(
        mygenomes_root, allow_missing=False, for_write=True
    )
    # Checked before a new destination entry folder is made.
    check_entry_writable(source)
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
    check_entry_writable(dest)
    add_files(dest, [moved])
    save_entry(dest)
    remove_files(source, [item.path])
    save_entry(source)
    return dest_person_id, dest.name
