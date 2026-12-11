"""Lab/generated origin edits across the owner and source catalogs of each
person's files, with ``library.json`` holding what no catalog records."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.mygenomes.files import Origin

from .library_browse import canonical_library_scope
from .library_catalog_io import PreparedCatalogSave, save_catalog
from .library_catalog_sync import explicit_catalog_origin, prepare_mygenomes_origins
from .library_metadata import (
    _batch_failure_error,
    _catalog_folders_for_path,
    _group_file_ids_by_person,
    refresh_mygenomes_overlays,
)
from .library_outputs import _dir_inside_scope
from .request_paths import PathGuard
from .request_validation import RequestError

if TYPE_CHECKING:
    from .library_registry import Registry, ResolvedScan
    from .transport import Library


def prepare_origin_updates(
    file_ids: list[str],
    origin: Origin,
    scanned: ResolvedScan,
    guard: PathGuard,
) -> tuple[list[PreparedCatalogSave], list[Path]]:
    """Prepare MyGenomes origin updates across owner and source catalogs."""
    owner_by_fid: dict[str, str | None] = {
        fid: scanned.files[fid][1] for fid in file_ids if fid in scanned.files
    }
    overlay_keys = {path_key(ov.folder) for ov in scanned.all_overlays()}
    by_folder: dict[str, tuple[Path, dict[str, tuple[Path, Origin]]]] = {}
    for fid in file_ids:
        path = scanned.locations[fid]
        for folder in _catalog_folders_for_path(path, owner_by_fid.get(fid), scanned):
            bucket = by_folder.setdefault(path_key(folder), (folder, {}))[1]
            bucket[path_key(path)] = (path, origin)
    scope = canonical_library_scope(guard)
    prepared: list[PreparedCatalogSave] = []
    affected_folders: list[Path] = []
    for folder_key, (folder, updates_map) in by_folder.items():
        affected_folders.append(folder)
        if item := prepare_mygenomes_origins(folder, guard, list(updates_map.values())):
            prepared.append(item)
        elif folder_key in overlay_keys:
            if not _dir_inside_scope(folder, scope):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Cannot change file origin because source catalog {folder} "
                    "is outside allowed writable folders.",
                )
            raise RequestError(
                409,
                "conflict",
                f"Cannot update authoritative genome-config.toml in {folder}.",
            )
    return prepared, affected_folders


def apply_origin_batch(
    file_ids: list[str],
    origin: Origin,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    guard: PathGuard,
    write_registry: Callable[[], None],
) -> None:
    """Validate and apply lab/generated origin toggles one person at a time."""
    owners: dict[str, str | None] = {
        file["id"]: scanned.files[file["id"]][1] for file in library["unassigned"]
    }
    person_names: dict[str, str] = {}
    for person in library["people"]:
        person_names[person["id"]] = person["name"]
        for file in person["files"]:
            owners[file["id"]] = person["id"]
    if any(fid not in owners for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    new_keys = sum(fid not in registry.origins for fid in file_ids)
    if len(registry.origins) + new_keys > max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")

    scope = canonical_library_scope(guard)
    overlay_keys = {path_key(ov.folder) for ov in scanned.all_overlays()}
    for fid in file_ids:
        path = scanned.locations[fid]
        for folder in _catalog_folders_for_path(path, owners[fid], scanned):
            if path_key(folder) in overlay_keys and not _dir_inside_scope(
                folder, scope
            ):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Cannot change file origin because source catalog {folder} "
                    "is outside allowed writable folders.",
                )

    groups = _group_file_ids_by_person(
        file_ids, owners, person_names, scanned, registry
    )
    multi_person = len(groups) > 1
    applied: list[str] = []
    for index, (pid, label, group_fids) in enumerate(groups):
        done: list[str] = []
        try:
            prepared, affected_folders = prepare_origin_updates(
                group_fids, origin, scanned, guard
            )
            saved, touched, save_error = _save_origin_catalogs(
                prepared, group_fids, scanned
            )
            if save_error is not None and not saved and not touched:
                raise save_error
            # Re-read every catalog this edit touched, the saved ones too
            # when a later save failed.
            refresh_mygenomes_overlays(
                scanned,
                [pid] if pid is not None else (),
                guard,
                folders=affected_folders,
            )
            all_overlays = scanned.all_overlays()
            # A file its catalogs now record with this origin has changed, even
            # when one of its catalogs failed to save (another catalog's record
            # decides it); any other needs library.json, so counts only once
            # that is written.
            done = [
                fid
                for fid in group_fids
                if (fid in saved or fid in touched)
                and explicit_catalog_origin(scanned.locations[fid], all_overlays)
                == origin
            ]
            if saved:
                before = {fid: registry.origins.get(fid) for fid in saved}
                for fid in saved:
                    if fid in done:
                        registry.origins.pop(fid, None)
                    else:
                        registry.origins[fid] = origin
                try:
                    write_registry()
                except BaseException:
                    _restore_origin_marks(registry, before)
                    raise
                done = [fid for fid in group_fids if fid in saved or fid in done]
            if save_error is not None:
                raise save_error
        except (OSError, RequestError) as error:
            unapplied = [item_label for _, item_label, _ in groups[index:]]
            rest = [fid for fid in group_fids if fid not in done]
            if done and not rest:
                # Every file's catalogs hold the change; only library.json,
                # which no longer decides them, wasn't written.
                applied = [*applied, label]
                unapplied = unapplied[1:]
            elif done:
                # Part of this person's files changed: name which ones.
                applied = [*applied, f"{label} ({_file_names(done, scanned)})"]
                unapplied[0] = f"{label} ({_file_names(rest, scanned)})"
            raise _batch_failure_error(
                error, applied, unapplied, multi_person=multi_person or bool(done)
            ) from error
        applied.append(label)


def _restore_origin_marks(registry: Registry, before: dict[str, Origin | None]) -> None:
    """Put back the in-memory marks a failed ``library.json`` write didn't save."""
    for fid, mark in before.items():
        if mark is None:
            registry.origins.pop(fid, None)
        else:
            registry.origins[fid] = mark


def _file_names(file_ids: Iterable[str], scanned: ResolvedScan) -> str:
    return ", ".join(
        scanned.files[fid][0]["name"] if fid in scanned.files else fid
        for fid in file_ids
    )


def _save_origin_catalogs(
    prepared: list[PreparedCatalogSave],
    file_ids: list[str],
    scanned: ResolvedScan,
) -> tuple[list[str], list[str], OSError | RequestError | None]:
    """Save one person's origin changes, catalog by catalog.

    Returns the files whose every catalog now holds the change, the files
    only some of whose catalogs do, and the error that stopped the saves: a
    file whose records span several catalogs is saved only once all of them
    are, but a saved one may already decide its origin.
    """
    folders_by_fid = {
        fid: {
            path_key(folder)
            for folder in _catalog_folders_for_path(
                scanned.locations[fid],
                scanned.files[fid][1] if fid in scanned.files else None,
                scanned,
            )
        }
        for fid in file_ids
    }
    pending = {path_key(item.mg_entry.folder) for item in prepared}
    committed: set[str] = set()
    for item in prepared:
        try:
            save_catalog(item)
        except (OSError, RequestError) as error:
            done = [fid for fid in file_ids if not folders_by_fid[fid] & pending]
            touched = [
                fid
                for fid in file_ids
                if fid not in done and folders_by_fid[fid] & committed
            ]
            return done, touched, error
        pending.discard(path_key(item.mg_entry.folder))
        committed.add(path_key(item.mg_entry.folder))
    return list(file_ids), [], None
