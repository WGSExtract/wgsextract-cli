"""MyGenomes ``genome-config.toml`` I/O, overlays, and catalog synchronization."""

from __future__ import annotations

import logging
import os
import stat
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, TypedDict

from wgsextract_cli.core.config import mygenomes_library
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_KEYS,
    GENOME_CONFIG_NAME,
    fastq_pairs,
)
from wgsextract_cli.core.mygenomes.catalog import (
    SINGLETS_FOLDER,
    CatalogFile,
    Entry,
    entry_from_raw,
    path_key,
)
from wgsextract_cli.core.mygenomes.files import (
    MAIN_ROLES,
    Origin,
    classify,
    generated_origin,
)
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    choose_primary,
    remove_files,
    set_entry_metadata,
    set_origin,
    set_primary,
)
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _linked, file_stamp
from .library_browse import (
    _directory,
    _entry_info,
    _open_file,
    canonical_library_scope,
)
from .library_catalog_io import (
    _MAX_CONFIG_BYTES,
    PreparedCatalogSave,
    prepare_catalog_save,
    save_catalog,
)
from .library_outputs import (
    _dir_inside_scope,
    _find_dir_parts_in_scope,
    _locate_dir_in_scope,
)
from .operations import PathGuard, RequestError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_FASTQ_PRIMARY_SLOTS = frozenset({"fastq_r1", "fastq_r2"})


class RemovedCatalogRecord(TypedDict, total=False):
    """MyGenomes catalog/exclusion state captured before unlisting a file."""

    person_id: str
    catalog: dict[str, Any]
    excluded_rel: str
    was_excluded: bool
    primary_slots: list[str]
    primary_mate: dict[str, str]
    primary_promoted: dict[str, str]


@dataclass(frozen=True)
class PrimaryUpdate:
    """Target paths and mate-clear flag for a primary-file mutation."""

    path: Path
    mate_path: Path | None = None
    clear_fastq_r2: bool = False


@dataclass(frozen=True)
class MyGenomesOverlay:
    """Read-only view of an entry's ``genome-config.toml`` metadata."""

    folder: Path
    first_tested: str
    created: bool
    primary_by_path: dict[str, str]
    origin_by_path: dict[str, Origin]
    excluded_keys: frozenset[str] = frozenset()


@dataclass(frozen=True)
class LoadedCatalog:
    """Result of reading ``genome-config.toml`` from a folder."""

    entry: Entry | None = None
    stamp: tuple[int, ...] | None = None
    unreadable: bool = False


@dataclass(frozen=True)
class OverlayReadResult:
    """Result of reading an overlay, distinguishing missing vs unreadable catalogs."""

    overlay: MyGenomesOverlay | None = None
    unreadable: bool = False


def _fastq_mate_slot(slot: str) -> str | None:
    if slot == "fastq_r1":
        return "fastq_r2"
    if slot == "fastq_r2":
        return "fastq_r1"
    return None


def _are_fastq_mates(r1: Path, r2: Path) -> bool:
    try:
        return fastq_pairs([r1, r2]) == [(r1, r2)]
    except (OSError, RuntimeError, ValueError):
        return False


def _mygenomes_root(scope: PathGuard) -> Path | None:
    try:
        raw = mygenomes_library()
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    try:
        candidate = Path(raw).expanduser().absolute()
    except (OSError, RuntimeError, ValueError):
        return None
    if not candidate.is_dir() or not _dir_inside_scope(candidate, scope):
        return None
    return candidate


def _has_marked_mygenomes_ancestor(
    folder: Path, mg_root: Path, scope: PathGuard
) -> bool:
    rel_parts = folder.relative_to(mg_root).parts
    for depth in range(1, len(rel_parts)):
        ancestor = mg_root.joinpath(*rel_parts[:depth])
        located = _locate_dir_in_scope(ancestor, scope)
        if located is None:
            return True
        anc_root, anc_parts = located
        try:
            with _directory(anc_root, anc_parts) as parent:
                for marker in (GENOME_CONFIG_NAME, WORKSPACE_FILE):
                    try:
                        _entry_info(parent, marker)
                        return True
                    except FileNotFoundError:
                        continue
        except (OSError, RequestError):
            return True
    return False


def _can_create_mygenomes_config(
    folder: Path, mg_root: Path | None, scope: PathGuard
) -> bool:
    if mg_root is None or folder == mg_root or not folder.is_relative_to(mg_root):
        return False
    return not _has_marked_mygenomes_ancestor(folder, mg_root, scope)


def _load_catalog(
    folder: Path | None, guard: PathGuard, *, allow_create: bool = True
) -> LoadedCatalog:
    """Load an existing MyGenomes entry via a pinned no-follow handle, tracking load stamp and errors."""
    if folder is None:
        return LoadedCatalog()
    scope = canonical_library_scope(guard)
    located = _find_dir_parts_in_scope(folder, scope)
    if located is None:
        return LoadedCatalog()
    root, folder_parts = located
    mg_root = _mygenomes_root(scope)
    in_mg_library = (
        mg_root is not None and folder != mg_root and folder.is_relative_to(mg_root)
    )
    entry_id = (
        folder.relative_to(mg_root).as_posix()
        if in_mg_library and mg_root is not None
        else folder.name
    )
    try:
        with _directory(root, folder_parts) as parent:
            try:
                info = _entry_info(parent, GENOME_CONFIG_NAME)
            except FileNotFoundError:
                if not allow_create or not _can_create_mygenomes_config(
                    folder, mg_root, scope
                ):
                    return LoadedCatalog()
                return LoadedCatalog(entry=entry_from_raw(folder, entry_id, {}))
            except OSError:
                return LoadedCatalog(unreadable=True)
            if (
                _linked(info)
                or not stat.S_ISREG(info.st_mode)
                or info.st_size > _MAX_CONFIG_BYTES
            ):
                return LoadedCatalog(unreadable=True)
            stamp = file_stamp(info)
            with _open_file(
                parent, root, (*folder_parts, GENOME_CONFIG_NAME), info
            ) as stream:
                raw_bytes = stream.read(_MAX_CONFIG_BYTES + 1)
            if len(raw_bytes) > _MAX_CONFIG_BYTES:
                return LoadedCatalog(unreadable=True)
    except RequestError as error:
        if error.code == "not_found":
            return LoadedCatalog()
        return LoadedCatalog(unreadable=True)
    except OSError:
        return LoadedCatalog(unreadable=True)
    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return LoadedCatalog(unreadable=True)
    if not isinstance(parsed, dict):
        return LoadedCatalog(unreadable=True)
    raw_entry = parsed.get("entry")
    if raw_entry is not None and not isinstance(raw_entry, dict):
        return LoadedCatalog(unreadable=True)
    raw_files = parsed.get("files")
    if raw_files is not None and (
        not isinstance(raw_files, list)
        or any(not isinstance(item, dict) for item in raw_files)
    ):
        return LoadedCatalog(unreadable=True)
    if isinstance(raw_entry, dict):
        raw_excluded = raw_entry.get("excluded")
        if raw_excluded is not None and not isinstance(raw_excluded, list):
            return LoadedCatalog(unreadable=True)
    try:
        mg_entry = entry_from_raw(folder, entry_id, parsed)
        _ = [path_key(path) for path in mg_entry.primary.values()]
        _ = [path_key(item.path) for item in mg_entry.files]
        _ = [path_key(folder / rel) for rel in mg_entry.excluded]
    except (RuntimeError, ValueError):
        return LoadedCatalog(unreadable=True)
    return LoadedCatalog(entry=mg_entry, stamp=stamp)


def _load_mygenomes_entry(
    folder: Path | None, guard: PathGuard, *, allow_create: bool = True
) -> Entry | None:
    """Load an existing MyGenomes entry for ``folder`` via a pinned no-follow handle."""
    return _load_catalog(folder, guard, allow_create=allow_create).entry


def _prepare_entry_save(
    mg_entry: Entry,
    guard: PathGuard,
    *,
    expected_stamp: tuple[int, ...] | None = None,
    check_stamp: bool = True,
) -> PreparedCatalogSave:
    scope = canonical_library_scope(guard)
    mg_root = _mygenomes_root(scope)
    allow_missing = _can_create_mygenomes_config(mg_entry.folder, mg_root, scope)
    return prepare_catalog_save(
        mg_entry,
        guard,
        allow_missing=allow_missing,
        expected_stamp=expected_stamp,
        check_stamp=check_stamp,
    )


def _save_mygenomes_entry(mg_entry: Entry, guard: PathGuard) -> None:
    """Atomically write ``genome-config.toml`` through a pinned no-follow handle."""
    save_catalog(_prepare_entry_save(mg_entry, guard, check_stamp=False))


def _overlay_from_entry(mg_entry: Entry | None) -> MyGenomesOverlay | None:
    if mg_entry is None:
        return None
    try:
        primary_by_path = {
            slot: path_key(path) for slot, path in mg_entry.primary.items()
        }
        origin_by_path: dict[str, Origin] = {
            path_key(f.path): f.origin for f in mg_entry.files
        }
        excluded_keys = frozenset(
            path_key(mg_entry.folder / rel) for rel in mg_entry.excluded
        )
    except (RuntimeError, ValueError):
        return None
    return MyGenomesOverlay(
        folder=mg_entry.folder,
        first_tested=mg_entry.first_tested,
        created=bool(mg_entry.created),
        primary_by_path=primary_by_path,
        origin_by_path=origin_by_path,
        excluded_keys=excluded_keys,
    )


def _read_overlay_result(
    folder: Path | None, guard: PathGuard, *, allow_create: bool
) -> OverlayReadResult:
    loaded = _load_catalog(folder, guard, allow_create=allow_create)
    if loaded.unreadable:
        return OverlayReadResult(unreadable=True)
    if loaded.entry is None:
        return OverlayReadResult()
    overlay = _overlay_from_entry(loaded.entry)
    if overlay is None:
        return OverlayReadResult(unreadable=True)
    return OverlayReadResult(overlay=overlay)


def read_mygenomes_overlay_status(
    folder: Path | None, guard: PathGuard
) -> OverlayReadResult:
    """Read ``genome-config.toml`` metadata for a person folder, reporting unreadable catalogs."""
    return _read_overlay_result(folder, guard, allow_create=True)


def read_existing_mygenomes_overlay_status(
    folder: Path | None, guard: PathGuard
) -> OverlayReadResult:
    """Read an existing ``genome-config.toml`` without synthesizing blank entries, reporting unreadable catalogs."""
    return _read_overlay_result(folder, guard, allow_create=False)


def read_mygenomes_overlay(
    folder: Path | None, guard: PathGuard
) -> MyGenomesOverlay | None:
    """Read ``genome-config.toml`` metadata for a scanned person folder."""
    return read_mygenomes_overlay_status(folder, guard).overlay


def read_existing_mygenomes_overlay(
    folder: Path | None, guard: PathGuard
) -> MyGenomesOverlay | None:
    """Read an existing ``genome-config.toml`` without synthesizing blank legacy entries."""
    return read_existing_mygenomes_overlay_status(folder, guard).overlay


@dataclass(frozen=True)
class SourceOverlayDiscovery:
    """Discovered source catalogs and whether provenance discovery hit a cap."""

    overlays: dict[str, MyGenomesOverlay]
    incomplete: bool = False


_MAX_SOURCE_SCAN_DIRS = 500
_MAX_MYGENOMES_DEPTH = 3


def _has_visible_subdir(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            return any(
                not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)
                for entry in entries
            )
    except OSError:
        return True


def _is_legacy_entry_folder(folder: Path) -> bool:
    """Whether ``folder`` is a MyGenomes leaf entry (workspace or legacy data folder)."""
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name == WORKSPACE_FILE and entry.is_file(
                    follow_symlinks=False
                ):
                    return True
                if (
                    folder.name != SINGLETS_FOLDER
                    and not entry.name.startswith(".")
                    and entry.is_file(follow_symlinks=False)
                    and classify(Path(entry.path))[0] in MAIN_ROLES
                ):
                    return True
    except OSError:
        return False
    return False


def _scan_mygenomes_overlays(
    mg_root: Path,
    scope: PathGuard,
    checked: set[str],
    discovered: dict[str, MyGenomesOverlay],
) -> bool:
    """Find existing ``genome-config.toml`` catalogs under ``mg_root`` without following symlinks.

    Returns ``True`` if directory, depth, or readability limits prevented a complete scan.
    """
    visited = 0
    incomplete = False
    stack: list[tuple[Path, int]] = [(mg_root, 0)]
    while stack and visited < _MAX_SOURCE_SCAN_DIRS:
        folder, depth = stack.pop()
        try:
            with os.scandir(folder) as entries:
                children = sorted(
                    (
                        Path(entry.path)
                        for entry in entries
                        if not entry.name.startswith(".")
                        and entry.is_dir(follow_symlinks=False)
                    ),
                    reverse=True,
                )
        except OSError:
            incomplete = True
            continue
        for child in children:
            if visited >= _MAX_SOURCE_SCAN_DIRS:
                incomplete = True
                break
            visited += 1
            if not scope.allows(child):
                continue
            key = path_key(child)
            found_entry = False
            result = read_existing_mygenomes_overlay_status(child, scope)
            if result.unreadable:
                incomplete = True
                found_entry = True
            elif result.overlay is not None:
                if key not in checked:
                    discovered[key] = result.overlay
                found_entry = True
            checked.add(key)
            if not found_entry and not _is_legacy_entry_folder(child):
                if depth + 1 < _MAX_MYGENOMES_DEPTH:
                    stack.append((child, depth + 1))
                elif _has_visible_subdir(child):
                    incomplete = True
    if stack and any(_has_visible_subdir(folder) for folder, _ in stack):
        incomplete = True
    return incomplete


def discover_source_overlays(
    locations: Iterable[Path],
    existing_folders: Collection[Path],
    guard: PathGuard,
    browse_guard: PathGuard,
    *,
    include_mygenomes: bool = True,
) -> SourceOverlayDiscovery:
    """Discover existing ``genome-config.toml`` overlays along ancestors and MyGenomes entries."""
    scopes = (canonical_library_scope(guard), canonical_library_scope(browse_guard))
    checked: set[str] = {path_key(folder) for folder in existing_folders}
    discovered: dict[str, MyGenomesOverlay] = {}
    incomplete = False
    for path in locations:
        for scope in scopes:
            if not scope.allows(path):
                continue
            current = path.parent
            while current != current.parent and scope.allows(current):
                key = path_key(current)
                if key not in checked:
                    checked.add(key)
                    result = read_existing_mygenomes_overlay_status(current, scope)
                    if result.unreadable:
                        incomplete = True
                    elif result.overlay is not None:
                        discovered[key] = result.overlay
                current = current.parent
    if include_mygenomes:
        seen_roots: set[str] = set()
        for scope in scopes:
            mg_root = _mygenomes_root(scope)
            if mg_root is None:
                continue
            root_key = path_key(mg_root)
            if root_key in seen_roots:
                continue
            seen_roots.add(root_key)
            if _scan_mygenomes_overlays(mg_root, scope, checked, discovered):
                incomplete = True
    return SourceOverlayDiscovery(overlays=discovered, incomplete=incomplete)


def _overlay_tuple(
    overlays: MyGenomesOverlay | Iterable[MyGenomesOverlay] | None,
) -> tuple[MyGenomesOverlay, ...]:
    if overlays is None:
        return ()
    if isinstance(overlays, MyGenomesOverlay):
        return (overlays,)
    return tuple(overlays)


def explicit_catalog_origin(
    path: Path,
    overlays: MyGenomesOverlay | Iterable[MyGenomesOverlay] | None,
) -> Origin | None:
    """Resolve an explicit ``[[files]]`` origin across all catalogs, failing closed to ``lab``."""
    key = path_key(path)
    found_generated = False
    for overlay in _overlay_tuple(overlays):
        origin = overlay.origin_by_path.get(key)
        if origin == "lab":
            return "lab"
        if origin == "generated":
            found_generated = True
    return "generated" if found_generated else None


def _enclosing_overlay(
    path: Path,
    overlays: tuple[MyGenomesOverlay, ...],
) -> MyGenomesOverlay | None:
    enclosing = [ov for ov in overlays if path.is_relative_to(ov.folder)]
    if not enclosing:
        return None
    return max(enclosing, key=lambda ov: len(ov.folder.parts))


def is_protected_catalog_file(
    path: Path,
    overlays: MyGenomesOverlay | Iterable[MyGenomesOverlay] | None,
) -> bool:
    """Return True if any catalog marks ``path`` as ``lab`` or excludes it without an explicit origin."""
    all_overlays = _overlay_tuple(overlays)
    explicit = explicit_catalog_origin(path, all_overlays)
    if explicit == "lab":
        return True
    if explicit is not None:
        return False
    key = path_key(path)
    return any(key in ov.excluded_keys for ov in all_overlays)


def effective_origin(
    file_id: str,
    path: Path,
    registry_origins: Mapping[str, Origin],
    overlays: MyGenomesOverlay | Iterable[MyGenomesOverlay] | None,
    *,
    from_job: bool = False,
) -> Origin:
    """Determine whether a file is ``lab`` or ``generated`` independent of assigned person."""
    all_overlays = _overlay_tuple(overlays)
    if (explicit := explicit_catalog_origin(path, all_overlays)) is not None:
        return explicit
    if file_id in registry_origins:
        return registry_origins[file_id]
    key = path_key(path)
    if any(key in ov.excluded_keys for ov in all_overlays):
        return "lab"
    if (enclosing := _enclosing_overlay(path, all_overlays)) is not None:
        return "generated" if (enclosing.created or generated_origin(path)) else "lab"
    if from_job or generated_origin(path):
        return "generated"
    return "lab"


def _is_active_entry_file(mg_entry: Entry, path: Path) -> bool:
    if not path.is_file() or mg_entry.is_excluded(path):
        return False
    if mg_entry.find(path) is not None:
        return True
    return path.absolute().is_relative_to(mg_entry.folder)


def _toml_slot_can_restore(
    current: Path | None,
    promoted: Mapping[str, str] | None,
    slot: str,
    *,
    allowed_path: Path | None = None,
) -> bool:
    if current is None:
        return True
    cur_key = path_key(current)
    if allowed_path is not None and cur_key == path_key(allowed_path):
        return True
    if promoted is None:
        return False
    promoted_key = promoted.get(slot)
    return bool(promoted_key) and cur_key == promoted_key


def _restore_toml_primary_slots(
    mg_entry: Entry,
    path: Path,
    record: RemovedCatalogRecord | None,
) -> bool:
    if not record or not path.is_file():
        return False
    primary_slots = record.get("primary_slots")
    if not isinstance(primary_slots, list):
        return False
    raw_promoted = record.get("primary_promoted")
    promoted: Mapping[str, str] | None = (
        raw_promoted if isinstance(raw_promoted, dict) else None
    )
    raw_mate = record.get("primary_mate")
    mate_slot_captured: str | None = None
    mate_path_captured: Path | None = None
    if isinstance(raw_mate, dict):
        m_slot = raw_mate.get("slot")
        m_path = raw_mate.get("path")
        if (
            isinstance(m_slot, str)
            and m_slot in _FASTQ_PRIMARY_SLOTS
            and isinstance(m_path, str)
            and m_path
        ):
            mate_slot_captured = m_slot
            parsed_mate = Path(m_path).expanduser()
            mate_path_captured = (
                parsed_mate
                if parsed_mate.is_absolute()
                else mg_entry.folder / parsed_mate
            )

    changed = False
    for slot in primary_slots:
        if not isinstance(slot, str) or slot not in GENOME_CONFIG_KEYS:
            continue
        current = mg_entry.primary
        mate_slot = _fastq_mate_slot(slot)
        if mate_slot is None:
            if not _toml_slot_can_restore(current.get(slot), promoted, slot):
                continue
            mg_entry.set_primary(slot, path)
            changed = True
            continue

        mate_path = mate_path_captured if mate_slot_captured == mate_slot else None
        if not _toml_slot_can_restore(
            current.get(slot), promoted, slot, allowed_path=path
        ) or not _toml_slot_can_restore(
            current.get(mate_slot), promoted, mate_slot, allowed_path=mate_path
        ):
            continue

        mg_entry.set_primary(slot, path)
        changed = True
        if mate_path is not None and _is_active_entry_file(mg_entry, mate_path):
            mg_entry.set_primary(mate_slot, mate_path)
        elif (existing_mate := current.get(mate_slot)) is not None:
            r1, r2 = (
                (path, existing_mate) if slot == "fastq_r1" else (existing_mate, path)
            )
            if not _are_fastq_mates(r1, r2):
                mg_entry.set_primary(mate_slot, None)
    return changed


def _raise_catalog_sync_error(action: str, error: Exception) -> NoReturn:
    if isinstance(error, RequestError):
        raise error
    if isinstance(error, OSError):
        raise RequestError(
            500,
            "catalog_save_failed",
            f"Could not save {GENOME_CONFIG_NAME} while {action}: {error}",
        ) from error
    raise RequestError(
        409,
        "conflict",
        f"Could not update {GENOME_CONFIG_NAME} while {action}: {error}",
    ) from error


def prepare_mygenomes_person(
    folder: Path | None,
    guard: PathGuard,
    *,
    name: str | None = None,
    first_tested: str | None = None,
) -> PreparedCatalogSave | None:
    """Prepare a person name/first_tested update for ``genome-config.toml``."""
    loaded = _load_catalog(folder, guard)
    if loaded.entry is None:
        return None
    try:
        set_entry_metadata(loaded.entry, name=name, first_tested=first_tested)
        return _prepare_entry_save(loaded.entry, guard, expected_stamp=loaded.stamp)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        _raise_catalog_sync_error("saving person metadata", error)


def sync_mygenomes_person(
    folder: Path | None,
    guard: PathGuard,
    *,
    name: str | None = None,
    first_tested: str | None = None,
) -> bool:
    """Sync person name/first_tested edits into ``genome-config.toml`` when applicable."""
    prepared = prepare_mygenomes_person(
        folder, guard, name=name, first_tested=first_tested
    )
    if prepared is None:
        return False
    save_catalog(prepared)
    return True


def prepare_mygenomes_primary(
    folder: Path | None,
    guard: PathGuard,
    update: PrimaryUpdate,
) -> PreparedCatalogSave | None:
    """Prepare a primary/default file update for ``genome-config.toml``."""
    loaded = _load_catalog(folder, guard)
    if loaded.entry is None:
        return None
    mg_entry = loaded.entry
    library_dir = mg_entry.folder.parent
    paths = [update.path] + ([update.mate_path] if update.mate_path else [])
    try:
        for path in paths:
            if mg_entry.find(path) is None and not path.absolute().is_relative_to(
                mg_entry.folder
            ):
                added = catalog_file(path, library_dir, user=True)
                added.origin = "generated" if generated_origin(path) else "lab"
                add_files(mg_entry, [added])
            set_primary(mg_entry, path, library=library_dir)
        if update.clear_fastq_r2:
            mg_entry.set_primary("fastq_r2", None)
        return _prepare_entry_save(mg_entry, guard, expected_stamp=loaded.stamp)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        _raise_catalog_sync_error("saving default file selection", error)


def sync_mygenomes_primary(
    folder: Path | None,
    guard: PathGuard,
    update: PrimaryUpdate,
) -> bool:
    """Sync primary/default file selection into ``genome-config.toml`` when applicable."""
    prepared = prepare_mygenomes_primary(folder, guard, update)
    if prepared is None:
        return False
    save_catalog(prepared)
    return True


def prepare_mygenomes_origins(
    folder: Path | None,
    guard: PathGuard,
    updates: list[tuple[Path, Origin]],
) -> PreparedCatalogSave | None:
    """Prepare lab/generated origin toggles for ``genome-config.toml``."""
    loaded = _load_catalog(folder, guard)
    if loaded.entry is None:
        return None
    mg_entry = loaded.entry
    library_dir = mg_entry.folder.parent
    try:
        for path, origin in updates:
            if mg_entry.find(path) is None and not path.absolute().is_relative_to(
                mg_entry.folder
            ):
                add_files(mg_entry, [catalog_file(path, library_dir, user=True)])
            set_origin(mg_entry, path, origin, library_dir)
        return _prepare_entry_save(mg_entry, guard, expected_stamp=loaded.stamp)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        _raise_catalog_sync_error("saving file origin", error)


def sync_mygenomes_origins(
    folder: Path | None,
    guard: PathGuard,
    updates: list[tuple[Path, Origin]],
) -> None:
    """Sync lab/generated origin toggles into ``genome-config.toml`` when applicable."""
    prepared = prepare_mygenomes_origins(folder, guard, updates)
    if prepared is not None:
        save_catalog(prepared)


def capture_mygenomes_removal(
    folder: Path | None,
    guard: PathGuard,
    person_id: str,
    paths: list[Path],
) -> dict[str, RemovedCatalogRecord]:
    """Capture existing catalog/exclusion/primary state before unlisting files."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return {}
    pre_primary = dict(mg_entry.primary)
    captured: dict[str, RemovedCatalogRecord] = {}
    for path in paths:
        record: RemovedCatalogRecord = {"person_id": person_id}
        existing = mg_entry.find(path)
        if existing is not None:
            record["catalog"] = existing.to_toml(mg_entry.folder)
        absolute = path.absolute()
        if absolute.is_relative_to(mg_entry.folder):
            record["excluded_rel"] = absolute.relative_to(mg_entry.folder).as_posix()
            record["was_excluded"] = mg_entry.is_excluded(absolute)
        key = path_key(path)
        toml_slots = [
            slot for slot, chosen in pre_primary.items() if path_key(chosen) == key
        ]
        if toml_slots:
            record["primary_slots"] = toml_slots
            for slot in toml_slots:
                mate_slot = _fastq_mate_slot(slot)
                if mate_slot is not None and (mate := pre_primary.get(mate_slot)):
                    try:
                        stored_mate = mate.relative_to(mg_entry.folder).as_posix()
                    except ValueError:
                        stored_mate = mate.as_posix()
                    record["primary_mate"] = {"slot": mate_slot, "path": stored_mate}
                    break
        if "catalog" in record or "excluded_rel" in record or "primary_slots" in record:
            captured[key] = record
    if any("primary_slots" in record for record in captured.values()):
        remove_files(mg_entry, paths)
        post_primary = mg_entry.primary
        for record in captured.values():
            slots = record.get("primary_slots")
            if not slots:
                continue
            tracked: set[str] = set(slots)
            for slot in slots:
                if mate_slot := _fastq_mate_slot(slot):
                    tracked.add(mate_slot)
            record["primary_promoted"] = {
                slot: path_key(post_primary[slot]) if slot in post_primary else ""
                for slot in sorted(tracked)
            }
    return captured


def prepare_mygenomes_remove_files(
    folder: Path | None,
    guard: PathGuard,
    paths: list[Path],
) -> PreparedCatalogSave | None:
    """Prepare file removals (unlisting) for ``genome-config.toml``."""
    loaded = _load_catalog(folder, guard)
    if loaded.entry is None:
        return None
    mg_entry = loaded.entry
    try:
        primary_before = {k: path_key(v) for k, v in mg_entry.primary.items()}
        removed = remove_files(mg_entry, paths)
        primary_after = {k: path_key(v) for k, v in mg_entry.primary.items()}
        if not removed and primary_after == primary_before:
            return None
        return _prepare_entry_save(mg_entry, guard, expected_stamp=loaded.stamp)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        _raise_catalog_sync_error("unlisting files", error)


def sync_mygenomes_remove_files(
    folder: Path | None,
    guard: PathGuard,
    paths: list[Path],
    *,
    best_effort: bool = False,
) -> None:
    """Sync file removals (unlisting) into ``genome-config.toml`` when applicable."""
    try:
        prepared = prepare_mygenomes_remove_files(folder, guard, paths)
        if prepared is not None:
            save_catalog(prepared)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        if best_effort:
            logging.warning(
                "Could not sync MyGenomes file removal for %s: %s", folder, error
            )
            return
        _raise_catalog_sync_error("unlisting files", error)


def prepare_mygenomes_restore_files(
    folder: Path | None,
    guard: PathGuard,
    restores: list[tuple[Path, RemovedCatalogRecord | None]],
) -> tuple[PreparedCatalogSave | None, bool]:
    """Prepare MyGenomes catalog/exclusion restoration.

    Returns ``(prepared_save, has_mygenomes_entry)``.
    """
    loaded = _load_catalog(folder, guard)
    if loaded.entry is None:
        return None, False
    mg_entry = loaded.entry
    try:
        changed = False
        for path, record in restores:
            catalog_table = record.get("catalog") if record else None
            if isinstance(catalog_table, dict):
                restored = CatalogFile.from_toml(catalog_table, mg_entry.folder)
                if restored is not None and mg_entry.find(restored.path) is None:
                    mg_entry.files.append(restored)
                    changed = True
            was_excluded = bool(record.get("was_excluded")) if record else False
            if not was_excluded:
                target_keys = {path_key(path)}
                if record and (rel := record.get("excluded_rel")):
                    target_keys.add(path_key(mg_entry.folder / rel))
                before = len(mg_entry.excluded)
                mg_entry.excluded = [
                    item
                    for item in mg_entry.excluded
                    if path_key(mg_entry.folder / item) not in target_keys
                ]
                if len(mg_entry.excluded) != before:
                    changed = True
        for path, record in restores:
            if _restore_toml_primary_slots(mg_entry, path, record):
                changed = True
        if changed:
            choose_primary(mg_entry)
            return (
                _prepare_entry_save(mg_entry, guard, expected_stamp=loaded.stamp),
                True,
            )
        return None, True
    except (
        OSError,
        RequestError,
        RuntimeError,
        UsageError,
        ValueError,
        WGSExtractError,
    ) as error:
        _raise_catalog_sync_error("restoring files", error)


def sync_mygenomes_restore_files(
    folder: Path | None,
    guard: PathGuard,
    restores: list[tuple[Path, RemovedCatalogRecord | None]],
) -> bool:
    """Reverse MyGenomes catalog/exclusion edits when files are restored."""
    prepared, synced = prepare_mygenomes_restore_files(folder, guard, restores)
    if prepared is not None:
        save_catalog(prepared)
    return synced
