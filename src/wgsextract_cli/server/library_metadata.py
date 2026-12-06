"""MyGenomes metadata synchronization and registry mutation helpers for the library."""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import sys
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import uuid4

from wgsextract_cli.core.config import mygenomes_library
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_KEYS,
    GENOME_CONFIG_NAME,
    format_genome_config,
)
from wgsextract_cli.core.mygenomes.catalog import (
    CatalogFile,
    Entry,
    entry_from_raw,
    path_key,
)
from wgsextract_cli.core.mygenomes.files import Origin, generated_origin
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    choose_primary,
    primary_slot,
    remove_files,
    set_entry_metadata,
    set_origin,
    set_primary,
)
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .library import _linked
from .library_browse import (
    _directory,
    _entry_info,
    _open_file,
    canonical_library_scope,
)
from .library_lineage import LibraryIdentity, LibraryResult
from .library_outputs import (
    SidecarStamp,
    VerifiedFile,
    _dir_inside_scope,
    _locate_dir_in_scope,
    delete_verified_outputs,
    removable_outputs_list,
    removable_outputs_plan,
    removable_outputs_version,
    unlink_verified_file,
    verified_indexes,
    verify_regular_file_in_root,
)
from .operations import PathGuard, RequestError
from .transport import GenomeKind, Library, LibraryFile, LibraryPerson

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

if TYPE_CHECKING:
    from .library_registry import Registry, ResolvedScan, Visibility

_KIND_TO_ROLE: dict[str, str] = {
    "BAM": "alignment",
    "CRAM": "alignment",
    "VCF": "vcf",
    "gVCF": "vcf",
    "FASTQ": "fastq",
    "RAW": "microarray",
}
_MAX_CONFIG_BYTES = 1 << 20


class RemovedCatalogRecord(TypedDict, total=False):
    """MyGenomes catalog/exclusion state captured before unlisting a file."""

    person_id: str
    catalog: dict[str, Any]
    excluded_rel: str
    was_excluded: bool
    primary_slots: list[str]


class RemovedPrimaryRecord(TypedDict):
    """Registry primary slots held by a file before it was unlisted."""

    person_id: str
    slots: list[str]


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


def file_primary_slot(kind: GenomeKind, path: Path) -> str | None:
    """Map a server ``LibraryFile`` kind and path to a MyGenomes primary slot."""
    role = _KIND_TO_ROLE.get(kind, "other")
    return primary_slot(role, path)


def _mygenomes_root(scope: PathGuard) -> Path | None:
    try:
        raw = mygenomes_library()
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    candidate = Path(raw).expanduser().absolute()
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


def _verify_writable_config(
    parent: int | Path, *, allow_missing: bool
) -> os.stat_result | None:
    try:
        info = _entry_info(parent, GENOME_CONFIG_NAME)
    except FileNotFoundError:
        if not allow_missing:
            raise RequestError(
                403,
                "path_not_allowed",
                "Refusing to create genome-config.toml outside MyGenomes.",
            ) from None
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to overwrite a symbolic link or non-regular genome-config.toml.",
        )
    return info


def _load_mygenomes_entry(folder: Path | None, guard: PathGuard) -> Entry | None:
    """Load an existing MyGenomes entry for ``folder`` via a pinned no-follow handle."""
    if folder is None:
        return None
    scope = canonical_library_scope(guard)
    located = _locate_dir_in_scope(folder, scope)
    if located is None:
        return None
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
                if not _can_create_mygenomes_config(folder, mg_root, scope):
                    return None
                return entry_from_raw(folder, entry_id, {})
            if (
                _linked(info)
                or not stat.S_ISREG(info.st_mode)
                or info.st_size > _MAX_CONFIG_BYTES
            ):
                return None
            with _open_file(
                parent, root, (*folder_parts, GENOME_CONFIG_NAME), info
            ) as stream:
                raw_bytes = stream.read(_MAX_CONFIG_BYTES + 1)
            if len(raw_bytes) > _MAX_CONFIG_BYTES:
                return None
    except (OSError, RequestError):
        return None
    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    raw_entry = parsed.get("entry")
    if raw_entry is not None and not isinstance(raw_entry, dict):
        return None
    raw_files = parsed.get("files")
    if raw_files is not None and (
        not isinstance(raw_files, list)
        or any(not isinstance(item, dict) for item in raw_files)
    ):
        return None
    if isinstance(raw_entry, dict):
        raw_excluded = raw_entry.get("excluded")
        if raw_excluded is not None and not isinstance(raw_excluded, list):
            return None
    return entry_from_raw(folder, entry_id, parsed)


def _save_mygenomes_entry(mg_entry: Entry, guard: PathGuard) -> None:
    """Atomically write ``genome-config.toml`` through a pinned no-follow handle."""
    scope = canonical_library_scope(guard)
    located = _locate_dir_in_scope(mg_entry.folder, scope)
    if located is None:
        raise RequestError(
            403,
            "path_not_allowed",
            "Refusing to write genome-config.toml outside allowed folders.",
        )
    root, folder_parts = located
    mg_root = _mygenomes_root(scope)
    allow_missing = _can_create_mygenomes_config(mg_entry.folder, mg_root, scope)
    document = mg_entry.to_document()
    payload = format_genome_config(document).encode("utf-8")
    tmp_name = f".{GENOME_CONFIG_NAME}.{uuid4().hex}.tmp"
    with _directory(root, folder_parts) as parent:
        existing = _verify_writable_config(parent, allow_missing=allow_missing)
        mode = stat.S_IMODE(existing.st_mode) & 0o777 if existing is not None else 0o600
        if sys.platform != "win32" and isinstance(parent, int):
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp_name, flags, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fchmod(stream.fileno(), mode)
                    os.fsync(stream.fileno())
                _verify_writable_config(parent, allow_missing=allow_missing)
                os.replace(
                    tmp_name,
                    GENOME_CONFIG_NAME,
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                )
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent)
                raise
        else:
            assert isinstance(parent, Path)
            tmp_path = parent / tmp_name
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                _verify_writable_config(parent, allow_missing=allow_missing)
                os.replace(tmp_path, parent / GENOME_CONFIG_NAME)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
                raise
    mg_entry.raw = document


def read_mygenomes_overlay(
    folder: Path | None, guard: PathGuard
) -> MyGenomesOverlay | None:
    """Read ``genome-config.toml`` metadata for a scanned person folder."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return None
    return MyGenomesOverlay(
        folder=mg_entry.folder,
        first_tested=mg_entry.first_tested,
        created=bool(mg_entry.created),
        primary_by_path={
            slot: path_key(path) for slot, path in mg_entry.primary.items()
        },
        origin_by_path={path_key(f.path): f.origin for f in mg_entry.files},
    )


def refresh_mygenomes_overlays(
    scanned: ResolvedScan, person_ids: Iterable[str], guard: PathGuard
) -> None:
    """Reload affected overlays after TOML sync, retaining checked file stamps."""
    for pid in set(person_ids):
        folder = scanned.person_folders.get(pid)
        if folder is None:
            continue
        overlay = read_mygenomes_overlay(folder, guard)
        if overlay is None:
            scanned.overlays.pop(pid, None)
        else:
            scanned.overlays[pid] = overlay


def effective_origin(
    file_id: str,
    path: Path,
    registry_origins: Mapping[str, Origin],
    overlay: MyGenomesOverlay | None,
    *,
    from_job: bool = False,
) -> Origin:
    """Determine whether a file is ``lab`` or ``generated``."""
    if overlay is not None:
        key = path_key(path)
        if key in overlay.origin_by_path:
            return overlay.origin_by_path[key]
    if file_id in registry_origins:
        return registry_origins[file_id]
    if overlay is not None and path.is_relative_to(overlay.folder):
        return "generated" if (overlay.created or generated_origin(path)) else "lab"
    if from_job or generated_origin(path):
        return "generated"
    return "lab"


def sync_mygenomes_person(
    folder: Path | None,
    guard: PathGuard,
    *,
    name: str | None = None,
    first_tested: str | None = None,
) -> None:
    """Sync person name/first_tested edits into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    try:
        set_entry_metadata(mg_entry, name=name, first_tested=first_tested)
        _save_mygenomes_entry(mg_entry, guard)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes metadata for {folder}: {error}")


def sync_mygenomes_primary(
    folder: Path | None,
    guard: PathGuard,
    update: PrimaryUpdate,
) -> None:
    """Sync primary/default file selection into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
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
        _save_mygenomes_entry(mg_entry, guard)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes primary for {folder}: {error}")


def sync_mygenomes_origins(
    folder: Path | None,
    guard: PathGuard,
    updates: list[tuple[Path, Origin]],
) -> None:
    """Sync lab/generated origin toggles into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    library_dir = mg_entry.folder.parent
    try:
        for path, origin in updates:
            if mg_entry.find(path) is None and not path.absolute().is_relative_to(
                mg_entry.folder
            ):
                add_files(mg_entry, [catalog_file(path, library_dir, user=True)])
            set_origin(mg_entry, path, origin, library_dir)
        _save_mygenomes_entry(mg_entry, guard)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes origins for {folder}: {error}")


def capture_mygenomes_removal(
    folder: Path | None,
    guard: PathGuard,
    person_id: str,
    paths: list[Path],
) -> dict[str, RemovedCatalogRecord]:
    """Capture existing catalog/exclusion state before unlisting files."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return {}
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
        toml_slots = [
            slot
            for slot, chosen in mg_entry.primary.items()
            if path_key(chosen) == path_key(path)
        ]
        if toml_slots:
            record["primary_slots"] = toml_slots
        if "catalog" in record or "excluded_rel" in record or "primary_slots" in record:
            captured[path_key(path)] = record
    return captured


def sync_mygenomes_remove_files(
    folder: Path | None, guard: PathGuard, paths: list[Path]
) -> None:
    """Sync file removals (unlisting) into ``genome-config.toml`` when applicable."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
    try:
        remove_files(mg_entry, paths)
        _save_mygenomes_entry(mg_entry, guard)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes file removal for {folder}: {error}")


def sync_mygenomes_restore_files(
    folder: Path | None,
    guard: PathGuard,
    restores: list[tuple[Path, RemovedCatalogRecord | None]],
) -> None:
    """Reverse MyGenomes catalog/exclusion edits when files are restored."""
    mg_entry = _load_mygenomes_entry(folder, guard)
    if mg_entry is None:
        return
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
            primary_slots = record.get("primary_slots") if record else None
            if isinstance(primary_slots, list):
                for slot in primary_slots:
                    if isinstance(slot, str) and slot in GENOME_CONFIG_KEYS:
                        mg_entry.set_primary(slot, path)
                        changed = True
        if changed:
            choose_primary(mg_entry)
            _save_mygenomes_entry(mg_entry, guard)
    except (OSError, RequestError, UsageError, WGSExtractError) as error:
        logging.debug(f"Could not sync MyGenomes file restore for {folder}: {error}")


def apply_primary_marks(
    person: LibraryPerson,
    person_id: str,
    scanned: ResolvedScan,
    registry: Registry,
) -> None:
    """Mark each person's effective primary files across alignment/vcf/fastq slots."""
    by_id = {file["id"]: file for file in person["files"]}
    by_path = {
        path_key(scanned.locations[file["id"]]): file["id"] for file in person["files"]
    }
    chosen: dict[str, str] = {}
    if overlay := scanned.overlays.get(person_id):
        for slot, target_key in overlay.primary_by_path.items():
            if fid := by_path.get(target_key):
                chosen[slot] = fid
    edit = registry.people.get(person_id, {})
    for slot, fid in edit.get("primary", {}).items():
        if not fid:
            chosen.pop(slot, None)
        elif fid in by_id:
            chosen[slot] = fid
    for fid in chosen.values():
        by_id[fid]["primary"] = True


def apply_job_origins(
    person: LibraryPerson,
    scanned: ResolvedScan,
    registry: Registry,
    results: Callable[[Collection[LibraryIdentity]], Iterable[LibraryResult]] | None,
) -> None:
    """Promote job-produced outputs to ``generated`` unless explicitly marked ``lab``."""
    if results is None:
        return
    identities: dict[LibraryIdentity, LibraryFile] = {}
    for file in person["files"]:
        fid = file["id"]
        if ident := LibraryIdentity.from_stamp(
            scanned.locations[fid], scanned.stamps[fid]
        ):
            identities[ident] = file
    if not identities:
        return
    overlay = scanned.overlays.get(person["id"])
    for result in results(identities.keys()):
        matched = identities.get(result.output)
        if matched is None or matched["id"] in registry.origins:
            continue
        if (
            overlay
            and overlay.origin_by_path.get(path_key(scanned.locations[matched["id"]]))
            == "lab"
        ):
            continue
        matched["origin"] = "generated"


def mutate_primary(
    person_id: str,
    file_id: str,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    *,
    mate_file_id: str | None = None,
) -> PrimaryUpdate:
    """Validate and store a primary-file update on ``registry``; return target paths."""
    person = next((item for item in library["people"] if item["id"] == person_id), None)
    if person is None:
        raise RequestError(404, "not_found", "This person is no longer available.")
    file = next((item for item in person["files"] if item["id"] == file_id), None)
    if file is None:
        raise RequestError(404, "not_found", "This file is no longer available.")
    path = scanned.locations[file_id]
    slot = file_primary_slot(file["kind"], path)
    if slot is None:
        raise RequestError(
            400,
            "usage",
            f"{file['name']} cannot be set as a default alignment, VCF, or FASTQ.",
        )
    mate_path: Path | None = None
    mate_slot: str | None = None
    if mate_file_id is not None:
        if mate_file_id == file_id:
            raise RequestError(
                400, "usage", "Paired default FASTQ files must be two distinct files."
            )
        mate_file = next(
            (item for item in person["files"] if item["id"] == mate_file_id), None
        )
        if mate_file is None:
            raise RequestError(404, "not_found", "This file is no longer available.")
        mate_path = scanned.locations[mate_file_id]
        mate_slot = file_primary_slot(mate_file["kind"], mate_path)
        if {slot, mate_slot} != {"fastq_r1", "fastq_r2"}:
            raise RequestError(
                400,
                "usage",
                "Paired default files must be read 1 and read 2 FASTQ mates.",
            )
    if person_id not in registry.people and len(registry.people) >= max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")
    person_edit = registry.people.setdefault(person_id, {})
    primary = dict(person_edit.get("primary", {}))
    primary[slot] = file_id
    clear_fastq_r2 = False
    if mate_file_id is not None and mate_slot is not None:
        primary[mate_slot] = mate_file_id
    elif slot == "fastq_r1":
        primary["fastq_r2"] = ""
        clear_fastq_r2 = True
    person_edit["primary"] = primary
    return PrimaryUpdate(path=path, mate_path=mate_path, clear_fastq_r2=clear_fastq_r2)


def mutate_origins(
    file_ids: list[str],
    origin: Origin,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
) -> dict[str, list[tuple[Path, Origin]]]:
    """Validate and store lab/generated origin toggles; return per-person sync map."""
    owners: dict[str, str | None] = {file["id"]: None for file in library["unassigned"]}
    for person in library["people"]:
        for file in person["files"]:
            owners[file["id"]] = person["id"]
    if any(fid not in owners for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    new_keys = sum(fid not in registry.origins for fid in file_ids)
    if len(registry.origins) + new_keys > max_records:
        raise RequestError(409, "conflict", "This library has reached its edit limit.")
    by_person: dict[str, list[tuple[Path, Origin]]] = {}
    for fid in file_ids:
        registry.origins[fid] = origin
        if (pid := owners[fid]) is not None:
            by_person.setdefault(pid, []).append((scanned.locations[fid], origin))
    return by_person


def mutate_visibility_batch(
    file_ids: list[str],
    listed: bool,
    library: Library,
    scanned: ResolvedScan,
    registry: Registry,
    max_records: int,
    guard: PathGuard,
) -> tuple[
    dict[str, list[Path]],
    dict[str, list[tuple[Path, RemovedCatalogRecord | None]]],
]:
    """Validate and apply batch visibility changes.

    Returns ``(unlisted_by_person, restored_by_person)`` for MyGenomes TOML sync.
    """
    valid: dict[str, str | None]
    if listed:
        valid = {file["id"]: None for file in library["unlisted"]}
    else:
        valid = {file["id"]: None for file in library["unassigned"]}
        for person in library["people"]:
            for file in person["files"]:
                valid[file["id"]] = person["id"]
    if any(fid not in valid for fid in file_ids):
        raise RequestError(404, "not_found", "This file is no longer available.")
    if not listed:
        new_keys = sum(fid not in registry.visibility for fid in file_ids)
        if len(registry.visibility) + new_keys > max_records:
            raise RequestError(
                409, "conflict", "This library has reached its edit limit."
            )
    unlisted_by_person: dict[str, list[Path]] = {}
    restored_by_person: dict[str, list[tuple[Path, RemovedCatalogRecord | None]]] = {}
    if not listed:
        per_person_fids: dict[str, list[str]] = {}
        for fid in file_ids:
            if (pid := valid[fid]) is not None:
                per_person_fids.setdefault(pid, []).append(fid)
        captured: dict[str, RemovedCatalogRecord] = {}
        for pid, fids in per_person_fids.items():
            captured.update(
                capture_mygenomes_removal(
                    scanned.person_folders.get(pid),
                    guard,
                    pid,
                    [scanned.locations[fid] for fid in fids],
                )
            )
        for fid in file_ids:
            record = captured.get(path_key(scanned.locations[fid]))
            held_slots: list[str] = []
            pid = valid[fid]
            if pid is not None:
                unlisted_by_person.setdefault(pid, []).append(scanned.locations[fid])
                edit: Any = registry.people.get(pid)
                if edit and "primary" in edit:
                    held_slots = [
                        slot
                        for slot, target in edit["primary"].items()
                        if target == fid
                    ]
                    edit["primary"] = {
                        slot: target
                        for slot, target in edit["primary"].items()
                        if target != fid
                    }
            vis_entry: Visibility = {
                "location": str(scanned.locations[fid]),
                "hidden": True,
            }
            if record is not None:
                vis_entry["mygenomes"] = record
            if held_slots and pid is not None:
                vis_entry["primary"] = {"person_id": pid, "slots": held_slots}
            registry.visibility[fid] = vis_entry
        return unlisted_by_person, restored_by_person

    for fid in file_ids:
        saved_entry = registry.visibility[fid]
        saved_record: RemovedCatalogRecord | None = saved_entry.get("mygenomes")
        saved_primary: RemovedPrimaryRecord | None = saved_entry.get("primary")
        if saved_primary is not None:
            p_pid = saved_primary.get("person_id")
            p_slots = saved_primary.get("slots")
            if isinstance(p_pid, str) and isinstance(p_slots, list):
                valid_slots = [
                    slot
                    for slot in p_slots
                    if isinstance(slot, str) and slot in GENOME_CONFIG_KEYS
                ]
                if valid_slots and (
                    p_pid in registry.people or len(registry.people) < max_records
                ):
                    person_edit = registry.people.setdefault(p_pid, {})
                    primary = dict(person_edit.get("primary", {}))
                    for slot in valid_slots:
                        primary[slot] = fid
                    person_edit["primary"] = primary
        pid = saved_record.get("person_id") if saved_record else None
        if pid is None and fid in scanned.files:
            pid = scanned.files[fid][1]
        if pid is not None:
            restored_by_person.setdefault(pid, []).append(
                (scanned.locations[fid], saved_record)
            )
        if fid in scanned.visibility_only:
            saved_entry["hidden"] = False
            saved_entry.pop("mygenomes", None)
            saved_entry.pop("primary", None)
        else:
            del registry.visibility[fid]
    return unlisted_by_person, restored_by_person


__all__ = [
    "MyGenomesOverlay",
    "PrimaryUpdate",
    "RemovedCatalogRecord",
    "RemovedPrimaryRecord",
    "SidecarStamp",
    "VerifiedFile",
    "apply_job_origins",
    "apply_primary_marks",
    "capture_mygenomes_removal",
    "delete_verified_outputs",
    "effective_origin",
    "file_primary_slot",
    "mutate_origins",
    "mutate_primary",
    "mutate_visibility_batch",
    "read_mygenomes_overlay",
    "refresh_mygenomes_overlays",
    "removable_outputs_list",
    "removable_outputs_plan",
    "removable_outputs_version",
    "sync_mygenomes_origins",
    "sync_mygenomes_person",
    "sync_mygenomes_primary",
    "sync_mygenomes_remove_files",
    "sync_mygenomes_restore_files",
    "unlink_verified_file",
    "verified_indexes",
    "verify_regular_file_in_root",
]
